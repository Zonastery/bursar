import { describe, expect, it, vi } from "vitest";
import { Decimal } from "decimal.js";
import type { BillingStore } from "../src/billing/billing-store.js";
import type { CheckoutIntentUpdate } from "../src/billing/contracts.js";
import {
  boundedDiagnosticMessage,
  optionalBoundedDiagnosticMessage,
} from "../src/shared/diagnostics.js";
import { BillingEventHandlers } from "../src/billing/event-handlers.js";
import { BillingEventProcessor } from "../src/billing/event-processor.js";
import { BillingEventRepository } from "../src/billing/postgres/repositories/event.js";
import { BillingSubscriptionRepository } from "../src/billing/postgres/repositories/subscription.js";
import type {
  BillingEvent,
  BillingSubscriptionState,
  BillingEventClaim,
  BillingPaymentInfo,
  BillingSubscriptionInfo,
} from "../src/billing/types/index.js";
import { BillingEventType } from "../src/billing/types/index.js";
import { StoreError } from "../src/errors.js";
import type { JsonObject } from "../src/shared/json.js";

const CLAIM_TOKEN = "00000000-0000-0000-0000-000000000003";
const BILLING_EVENT_ID = "00000000-0000-0000-0000-000000000004";

function testStore(value: Partial<BillingStore>): BillingStore {
  // SAFETY: Each fixture implements the BillingStore methods exercised by its scenario.
  const store = value as BillingStore;
  store.withBillingEventTransaction ??= async (action) => action(store);
  return store;
}

interface InvalidEventFields {
  unexpected?: boolean;
  payment?: JsonObject;
  subscription?: JsonObject;
}
interface InvalidBillingEventCandidate extends BillingEvent {
  payment: BillingPaymentInfo & JsonObject;
  subscription: BillingSubscriptionInfo & JsonObject;
  unexpected?: boolean;
}
type InvalidEventFixture = [description: string, invalid: InvalidEventFields];

function claimedStore() {
  const claimBillingEvent = vi.fn<BillingStore["claimBillingEvent"]>().mockResolvedValue({
    status: "claimed",
    claimToken: CLAIM_TOKEN,
    billingEventId: BILLING_EVENT_ID,
  });
  return {
    claimBillingEvent,
    completeBillingEvent: vi.fn().mockResolvedValue(true),
    failBillingEvent: vi.fn().mockResolvedValue(true),
    upsertBillingCustomer: vi.fn().mockResolvedValue(undefined),
  };
}

function event(eventId: string, eventType: BillingEventType): BillingEvent {
  return {
    provider: "stripe",
    eventId,
    eventType,
    occurredAt: "2026-08-05T00:00:00Z",
  };
}

describe("BillingEventProcessor lifecycle acknowledgements", () => {
  it.each([
    [BillingEventType.DISPUTE_CREATED, "needs_response", "dispute_recorded"],
    [BillingEventType.DISPUTE_CLOSED, "won", "dispute_closed"],
  ] as const)("records %s with its distinct acknowledgement", async (type, status, action) => {
    const store = testStore({ ...claimedStore(), upsertBillingDispute: vi.fn() });
    const dispute = { providerDisputeId: "dispute_1", providerPaymentId: "pay_1", status };
    const payload = { ...event("evt_dispute", type), dispute };
    await expect(new BillingEventProcessor(store).ingestBillingEvent(payload)).resolves.toEqual({
      handled: true,
      action,
    });
    expect(store.upsertBillingDispute).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({
        ...dispute,
        provider: "stripe",
        providerUpdatedAt: payload.occurredAt,
      }),
    );
  });

  it.each([null, { status: "failed" }, { status: "pending" }])(
    "defers a Paddle adjustment before claiming until its payment succeeds (%o)",
    async (payment) => {
      const store = testStore({
        ...claimedStore(),
        getBillingPayment: vi.fn().mockResolvedValue(payment),
      });
      const processor = new BillingEventProcessor(store);
      const result = await processor.ingestBillingEvent({
        ...event("evt_refund", BillingEventType.REFUND_CREATED),
        provider: "paddle",
        refund: {
          providerPaymentId: "txn_pending",
          providerRefundId: "adj_refund",
          amountMinor: 100,
          currency: "USD",
          status: "succeeded",
        },
      });
      expect(result).toEqual({ handled: false, error: "subscription_lifecycle_pending" });
      expect(store.getBillingPayment).toHaveBeenCalledWith("paddle", "txn_pending");
      expect(store.claimBillingEvent).not.toHaveBeenCalled();
    },
  );

  it("rejects Paddle checkout events without a verifiable transaction binding", async () => {
    const store = testStore(claimedStore());
    const processor = new BillingEventProcessor(store);
    const checkout = {
      ...event("evt_expired", BillingEventType.CHECKOUT_EXPIRED),
      provider: "paddle",
      accountId: CLAIM_TOKEN,
    };
    expect(await processor.ingestBillingEvent(checkout)).toEqual({
      handled: false,
      error: "invalid_request",
    });
    await expect(
      processor.ingestBillingEvent({
        ...checkout,
        metadata: { paddle_transaction_id: "txn_checkout", checkout_intent_id: BILLING_EVENT_ID },
      }),
    ).rejects.toThrow("Paddle requires checkout session verification");
    expect(store.claimBillingEvent).not.toHaveBeenCalled();
  });

  it("defers a Dodo cycle payment without consuming a claim until the lifecycle arrives", async () => {
    let persisted: BillingSubscriptionState | null = null;
    const store = testStore({
      ...claimedStore(),
      getBillingSubscription: vi.fn(async () => persisted),
      upsertBillingSubscription: vi.fn(async (state: BillingSubscriptionState) => {
        persisted = {
          ...state,
          subscriptionId: "00000000-0000-0000-0000-000000000002",
          cycleGrantCredits: null,
        };
      }),
      upsertBillingPayment: vi.fn().mockResolvedValue("payment-1"),
      getBillingPayment: vi.fn().mockResolvedValue({ status: "succeeded" }),
      reconcileSubscriptionEntitlement: vi.fn().mockResolvedValue("applied"),
      upsertBillingInvoice: vi.fn(),
      updateCheckoutIntent: vi.fn(),
    });
    store.withBillingEventTransaction = async (action) => action(store);
    const processor = new BillingEventProcessor(store);
    const payload: BillingEvent = {
      ...event("payment-first", BillingEventType.PAYMENT_SUCCEEDED),
      provider: "dodo",
      accountId: "user-1",
      subscription: { providerSubscriptionId: "sub-1", status: "active" },
      payment: {
        providerPaymentId: "pay-1",
        amountMinor: 399,
        taxMinor: 72,
        currency: "USD",
        purpose: "subscription",
        status: "succeeded",
      },
    };
    expect(await processor.ingestBillingEvent(payload)).toEqual({
      handled: false,
      error: "subscription_lifecycle_pending",
    });
    expect(store.claimBillingEvent).not.toHaveBeenCalled();
    expect(store.upsertBillingSubscription).not.toHaveBeenCalled();

    // SAFETY: The fixture supplies the fields read by the renewal path; other
    // persistence fields are irrelevant to this ordering test.
    persisted = {
      provider: "dodo",
      providerSubscriptionId: "sub-1",
      userId: "user-1",
      status: "active",
      subscriptionId: "00000000-0000-0000-0000-000000000002",
      cycleGrantCredits: null,
    } as BillingSubscriptionState;
    expect(await processor.ingestBillingEvent(payload)).toEqual({
      handled: true,
      action: "payment_succeeded",
    });
    expect(store.claimBillingEvent).toHaveBeenCalledOnce();
    expect(store.upsertBillingInvoice).toHaveBeenCalledWith(
      expect.objectContaining({ amountPaidMinor: 471, amountDueMinor: 471 }),
    );
  });
  it.each([
    ["stripe", "owner", true],
    ["stripe", "other", false],
    ["dodo", "owner", false],
  ] as const)(
    "binds checkout completion to provider %s and account %s",
    async (provider, accountId, matches) => {
      const store = {
        ...claimedStore(),
        updateCheckoutIntent: vi.fn(async (_id: string, update: CheckoutIntentUpdate) => {
          if (
            update.expectedOwner?.provider !== "stripe" ||
            update.expectedOwner.accountId !== "owner"
          ) {
            throw new Error("checkout intent transition rejected");
          }
        }),
      };
      const processor = new BillingEventProcessor(testStore(store));
      const result = await processor.ingestBillingEvent({
        ...event("evt_checkout_owner", BillingEventType.CHECKOUT_COMPLETED),
        provider,
        accountId,
        metadata: { checkout_intent_id: "intent" },
      });
      expect(result.handled).toBe(matches);
      expect(store.updateCheckoutIntent).toHaveBeenCalledWith("intent", {
        status: "completed",
        expectedOwner: { provider, accountId },
      });
      expect(store.completeBillingEvent).toHaveBeenCalledTimes(matches ? 1 : 0);
    },
  );
  it.each([1, 2, 3] as const)(
    "sends Dodo identity version %s only in the claim envelope",
    async (version) => {
      const store = claimedStore();
      store.claimBillingEvent.mockResolvedValue({ status: "duplicate" });
      const processor = new BillingEventProcessor(testStore(store));
      await processor.ingestBillingEvent({
        ...event("dodo-event", BillingEventType.CHECKOUT_EXPIRED),
        provider: "dodo",
        dodoIdentityVersion: version,
      });
      expect(store.claimBillingEvent.mock.calls[0]?.[3]).toMatchObject({
        __bursarDodoIdentity: version,
      });
      expect(store.claimBillingEvent.mock.calls[0]?.[3]).not.toHaveProperty("dodoIdentityVersion");
    },
  );
  it.each([
    ["pending", true],
    ["requires_action", true],
    ["succeeded", false],
    ["refunded", false],
    ["disputed", false],
    ["canceled", false],
  ])("records a late invoice failure for an existing %s attempt: %s", async (status, updates) => {
    const store = {
      ...claimedStore(),
      observeBillingInvoiceOutcome: vi.fn().mockResolvedValue(false),
      getBillingPayment: vi.fn().mockResolvedValue({ status }),
      upsertBillingPayment: vi.fn().mockResolvedValue("payment"),
      upsertBillingSubscription: vi.fn(),
      updateCheckoutIntent: vi.fn(),
    };
    const processor = new BillingEventProcessor(testStore(store));
    const result = await processor.ingestBillingEvent({
      ...event(`evt_late_${status}`, BillingEventType.PAYMENT_FAILED),
      accountId: "account",
      invoice: {
        providerInvoiceId: "in_settled",
        status: "open",
        amountPaidMinor: 0,
        amountDueMinor: 1000,
        currency: "USD",
      },
      payment: {
        providerPaymentId: "pi_failed_attempt",
        amountMinor: 1000,
        taxMinor: 0,
        currency: "USD",
        purpose: "subscription",
        status: "failed",
      },
      subscription: { providerSubscriptionId: "sub" },
      metadata: { checkout_intent_id: "intent" },
    });
    expect(result).toEqual({ handled: true, action: "stale_payment_event" });
    if (updates) {
      expect(store.upsertBillingPayment).toHaveBeenCalledWith(
        expect.objectContaining({
          providerPaymentId: "pi_failed_attempt",
          providerInvoiceId: "in_settled",
          userId: "account",
          status: "failed",
          providerUpdatedAt: "2026-08-05T00:00:00Z",
        }),
      );
    } else {
      expect(store.upsertBillingPayment).not.toHaveBeenCalled();
    }
    expect(store.upsertBillingSubscription).not.toHaveBeenCalled();
    expect(store.updateCheckoutIntent).not.toHaveBeenCalled();
    expect(store.completeBillingEvent).toHaveBeenCalledOnce();
  });

  it("rejects a paid invoice with a non-paid status before claiming it", async () => {
    const store = claimedStore();
    const processor = new BillingEventProcessor(testStore(store));
    await expect(
      processor.ingestBillingEvent({
        ...event("evt_invalid_invoice_paid", BillingEventType.INVOICE_PAID),
        accountId: "account",
        invoice: {
          providerInvoiceId: "in_invalid",
          status: "open",
          amountPaidMinor: 0,
          amountDueMinor: 1000,
          currency: "USD",
        },
      }),
    ).rejects.toThrow(TypeError);
    expect(store.claimBillingEvent).not.toHaveBeenCalled();
  });

  it("rejects an invoice failure without an invoice before claiming it", async () => {
    const store = claimedStore();
    const processor = new BillingEventProcessor(testStore(store));
    await expect(
      processor.ingestBillingEvent({
        ...event("evt_missing_failed_invoice", BillingEventType.INVOICE_PAYMENT_FAILED),
        accountId: "account",
        subscription: { providerSubscriptionId: "sub" },
      }),
    ).rejects.toThrow(TypeError);
    expect(store.claimBillingEvent).not.toHaveBeenCalled();
  });

  it("does not mark a subscription past due for a failed noncycle payment", async () => {
    const store = {
      ...claimedStore(),
      upsertBillingPayment: vi.fn().mockResolvedValue("payment"),
      getBillingPayment: vi.fn().mockResolvedValue({
        status: "failed",
        providerUpdatedAt: "2026-08-05T00:00:00Z",
      }),
      updateAutoRechargeAttemptByProviderPayment: vi.fn().mockResolvedValue(false),
      upsertBillingSubscription: vi.fn(),
    };
    const processor = new BillingEventProcessor(testStore(store));
    await expect(
      processor.ingestBillingEvent({
        ...event("evt_noncycle_failed", BillingEventType.PAYMENT_FAILED),
        accountId: "account",
        subscription: { providerSubscriptionId: "sub", cyclePayment: false },
        payment: {
          providerPaymentId: "pay",
          amountMinor: 100,
          taxMinor: 0,
          currency: "USD",
          purpose: "subscription",
          status: "failed",
        },
      }),
    ).resolves.toEqual({ handled: true, action: "payment_failed_recorded" });
    expect(store.upsertBillingSubscription).not.toHaveBeenCalled();
  });

  it.each(["succeeded", "failed"] as const)(
    "retries an early recharge %s webhook until its provider payment is bound",
    async (status) => {
      const store = {
        ...claimedStore(),
        resolveCreditTopup: vi.fn().mockResolvedValue({
          topupId: "topup",
          topupKey: "pack",
          creditsPerUnit: new Decimal(10),
          amountMinor: 100,
          currency: "USD",
          taxBehavior: "unspecified",
          minQuantity: 1,
          maxQuantity: 1,
          minAmountMinor: 100,
          maxAmountMinor: 100,
        }),
        upsertBillingPayment: vi.fn().mockResolvedValue("payment"),
        getBillingPayment: vi.fn().mockResolvedValue({
          status,
          providerUpdatedAt: "2026-08-05T00:00:00Z",
        }),
        grantBillingCredit: vi.fn().mockResolvedValue({ errorCode: null }),
        updateAutoRechargeAttemptByProviderPayment: vi.fn().mockResolvedValue(false),
      };
      const processor = new BillingEventProcessor(testStore(store));
      const result = await processor.ingestBillingEvent({
        ...event(
          `evt_recharge_${status}`,
          status === "succeeded"
            ? BillingEventType.PAYMENT_SUCCEEDED
            : BillingEventType.PAYMENT_FAILED,
        ),
        accountId: "account",
        metadata: { auto_recharge_attempt_id: "attempt" },
        payment: {
          providerPaymentId: "pay_1",
          amountMinor: 100,
          taxMinor: 0,
          currency: "USD",
          purpose: "credit_topup",
          status,
          refs: { priceId: "price_1" },
        },
      });
      expect(result).toEqual({
        handled: false,
        error: "recharge_payment_not_bound",
      });
      if (status === "succeeded") {
        expect(store.grantBillingCredit).toHaveBeenCalledWith({
          paymentId: "payment",
          topupId: "topup",
          configuredCredits: new Decimal(10),
          quantity: 1,
          billingEventId: BILLING_EVENT_ID,
        });
      } else {
        expect(store.grantBillingCredit).not.toHaveBeenCalled();
      }
      expect(store.updateAutoRechargeAttemptByProviderPayment).toHaveBeenCalledWith(
        expect.objectContaining({
          expectedAttemptId: "attempt",
          expectedUserId: "account",
        }),
      );
      expect(store.completeBillingEvent).not.toHaveBeenCalled();
    },
  );

  it.each(["checkout_intent_id", "auto_recharge_attempt_id"])(
    "rejects a top-up with non-string %s before resolving credits",
    async (key) => {
      const store = testStore({ ...claimedStore(), resolveCreditTopup: vi.fn() });
      const result = await new BillingEventProcessor(store).ingestBillingEvent({
        ...event("evt_invalid_topup", BillingEventType.PAYMENT_SUCCEEDED),
        accountId: "account",
        metadata: { [key]: 123 },
        payment: {
          providerPaymentId: "pay_1",
          amountMinor: 100,
          taxMinor: 0,
          currency: "USD",
          purpose: "credit_topup",
          status: "succeeded",
          refs: { priceId: "price_1" },
        },
      });
      expect(result).toEqual({ handled: false, error: "invalid_checkout_intent" });
      expect(store.resolveCreditTopup).not.toHaveBeenCalled();
    },
  );

  it.each(["account", "catalog"] as const)(
    "does not acknowledge a paid top-up without its %s mapping",
    async (missing) => {
      const store = {
        ...claimedStore(),
        getBillingPayment: vi.fn().mockResolvedValue(null),
        resolveCreditTopup: vi.fn().mockResolvedValue(null),
        upsertBillingPayment: vi.fn().mockResolvedValue("payment"),
      };
      const processor = new BillingEventProcessor(testStore(store));
      const result = await processor.ingestBillingEvent({
        ...event(`evt_missing_${missing}`, BillingEventType.PAYMENT_SUCCEEDED),
        accountId: missing === "catalog" ? "account" : undefined,
        payment: {
          providerPaymentId: "pay_1",
          amountMinor: 100,
          taxMinor: 0,
          currency: "USD",
          purpose: "credit_topup",
          status: "succeeded",
          refs: { priceId: "price_missing" },
        },
      });
      expect(result).toEqual({
        handled: false,
        error: missing === "account" ? "account_not_found" : "topup_reference_unresolved",
      });
      expect(store.completeBillingEvent).not.toHaveBeenCalled();
    },
  );

  it("retries a refund arriving before its payment identifies the account", async () => {
    const store = {
      ...claimedStore(),
      getBillingPayment: vi.fn().mockResolvedValue(null),
    };
    const processor = new BillingEventProcessor(testStore(store));
    const result = await processor.ingestBillingEvent({
      ...event("evt_early_refund", BillingEventType.REFUND_CREATED),
      refund: {
        providerRefundId: "re_1",
        providerPaymentId: "pay_1",
        amountMinor: 100,
        currency: "USD",
        status: "succeeded",
      },
    });
    expect(result).toEqual({ handled: false, error: "account_not_found" });
    expect(store.completeBillingEvent).not.toHaveBeenCalled();
  });

  it("retries a refund while its top-up grant is not yet available", async () => {
    const store = {
      ...claimedStore(),
      upsertBillingRefund: vi.fn().mockResolvedValue("refund_grant_not_found"),
    };
    const processor = new BillingEventProcessor(testStore(store));
    const result = await processor.ingestBillingEvent({
      ...event("evt_early_grant_refund", BillingEventType.REFUND_CREATED),
      accountId: "account",
      refund: {
        providerRefundId: "re_1",
        providerPaymentId: "pay_1",
        amountMinor: 100,
        currency: "USD",
        status: "succeeded",
      },
    });
    expect(result).toEqual({ handled: false, error: "refund_grant_not_found" });
    expect(store.completeBillingEvent).not.toHaveBeenCalled();
  });

  it.each<InvalidEventFixture>([
    ["unknown top-level fields", { unexpected: true }],
    ["invalid nested statuses", { payment: { status: "mystery" } }],
    ["coerced nested booleans", { subscription: { cancelAtPeriodEnd: "false" } }],
    ["null cycle classification", { subscription: { cyclePayment: null } }],
  ])("rejects %s before claiming the event", async (_description, invalid) => {
    const store = claimedStore();
    const processor = new BillingEventProcessor(testStore(store));
    const payment: BillingPaymentInfo & JsonObject = {
      providerPaymentId: "pay_1",
      amountMinor: 100,
      taxMinor: 0,
      currency: "USD",
      purpose: "credit_topup",
      status: "succeeded",
    };
    if (invalid.payment) Object.assign(payment, invalid.payment);
    const subscription: BillingSubscriptionInfo & JsonObject = {
      providerSubscriptionId: "sub_1",
    };
    if (invalid.subscription) Object.assign(subscription, invalid.subscription);
    const candidate: InvalidBillingEventCandidate = {
      provider: "stripe",
      eventId: "evt_invalid",
      eventType: BillingEventType.PAYMENT_SUCCEEDED,
      occurredAt: "2026-08-05T00:00:00Z",
      payment,
      subscription,
    };
    if (invalid.unexpected === true) candidate.unexpected = true;

    await expect(processor.ingestBillingEvent(candidate)).rejects.toThrow(TypeError);
    expect(store.claimBillingEvent).not.toHaveBeenCalled();
  });

  it.each([
    [{ status: "invalid_request" }, "invalid_request"],
    [{ status: "idempotency_conflict", billingEventId: BILLING_EVENT_ID }, "idempotency_conflict"],
    [{ status: "max_retries_exceeded", billingEventId: BILLING_EVENT_ID }, "max_retries_exceeded"],
    [{ status: "retry" }, "claim_failed_retry"],
  ] satisfies Array<[BillingEventClaim, string]>)(
    "surfaces an unclaimed event as %s",
    async (claim, expectedError) => {
      const store = claimedStore();
      store.claimBillingEvent.mockResolvedValue(claim);
      const processor = new BillingEventProcessor(testStore(store));

      const result = await processor.ingestBillingEvent({
        ...event(`evt_${expectedError}`, BillingEventType.INVOICE_CREATED),
        invoice: {
          providerInvoiceId: `in_${expectedError}`,
          status: "draft",
          amountPaidMinor: 0,
          amountDueMinor: 1000,
          currency: "USD",
        },
      });

      expect(result).toEqual({ handled: false, error: expectedError });
      expect(store.completeBillingEvent).not.toHaveBeenCalled();
      expect(store.failBillingEvent).not.toHaveBeenCalled();
    },
  );

  it("reports and requeues a rejected completion", async () => {
    const store = claimedStore();
    store.completeBillingEvent.mockResolvedValue(false);
    const processor = new BillingEventProcessor(testStore(store));

    const result = await processor.ingestBillingEvent({
      ...event("evt_completion_rejected", BillingEventType.INVOICE_UPCOMING),
      invoice: {
        providerInvoiceId: "invoice-upcoming",
        status: "draft",
        amountPaidMinor: 0,
        amountDueMinor: 1000,
        currency: "USD",
      },
    });

    expect(result).toEqual({
      handled: false,
      error: "billing_event_completion_rejected",
    });
    expect(store.failBillingEvent).toHaveBeenCalledWith(
      "stripe",
      "evt_completion_rejected",
      CLAIM_TOKEN,
      "billing_event_completion_rejected",
    );
  });

  it("fires non-payment callbacks only after the event is completed", async () => {
    const store = claimedStore();
    store.completeBillingEvent.mockResolvedValueOnce(false).mockResolvedValueOnce(true);
    const callback = vi.fn();
    const processor = new BillingEventProcessor(testStore(store), {
      eventHandlers: { [BillingEventType.CUSTOMER_CREATED]: callback },
    });
    const customerEvent: BillingEvent = {
      ...event("evt_customer_callback", BillingEventType.CUSTOMER_CREATED),
      accountId: "account",
      customer: { providerCustomerId: "cus_callback" },
    };

    expect((await processor.ingestBillingEvent(customerEvent)).handled).toBe(false);
    expect(callback).not.toHaveBeenCalled();
    expect((await processor.ingestBillingEvent(customerEvent)).handled).toBe(true);
    expect(callback).toHaveBeenCalledOnce();
    expect(store.completeBillingEvent.mock.invocationCallOrder[1]).toBeLessThan(
      callback.mock.invocationCallOrder[0]!,
    );
  });

  it("fails an unhandled event instead of completing it", async () => {
    const store = claimedStore();
    const processor = new BillingEventProcessor(testStore(store));

    const result = await processor.ingestBillingEvent({
      ...event("evt_unhandled", BillingEventType.INVOICE_CREATED),
      invoice: {
        providerInvoiceId: "invoice-created",
        status: "draft",
        amountPaidMinor: 0,
        amountDueMinor: 1000,
        currency: "USD",
      },
    });

    expect(result).toEqual({ handled: false, error: "unhandled_event_type" });
    expect(store.completeBillingEvent).not.toHaveBeenCalled();
    expect(store.failBillingEvent).toHaveBeenCalledWith(
      "stripe",
      "evt_unhandled",
      CLAIM_TOKEN,
      "unhandled_event_type",
    );
  });

  it.each(["   ", `  ${"x".repeat(9_000)}  `])(
    "persists only the processing error type for %j",
    async (rawMessage) => {
      const store = claimedStore();
      store.upsertBillingCustomer.mockRejectedValue(new Error(rawMessage));
      const processor = new BillingEventProcessor(testStore(store));

      const result = await processor.ingestBillingEvent({
        ...event("evt_failure_message", BillingEventType.CUSTOMER_CREATED),
        accountId: "00000000-0000-0000-0000-000000000001",
        customer: { providerCustomerId: "cus_failure" },
      });

      expect(result).toEqual({
        handled: false,
        error: "billing_event_processing_failed:Error",
      });
      expect(store.failBillingEvent).toHaveBeenCalledWith(
        "stripe",
        "evt_failure_message",
        CLAIM_TOKEN,
        "billing_event_processing_failed:Error",
      );
    },
  );
});

describe("billing diagnostic and repository boundaries", () => {
  it("maps only the explicit atomic subscription conflict sentinel", async () => {
    const query = vi.fn().mockResolvedValueOnce([{ id: null }]);
    const repository = new BillingSubscriptionRepository(query);
    await expect(
      repository.upsert({
        userId: "00000000-0000-0000-0000-000000000001",
        provider: "stripe",
        providerSubscriptionId: "sub-new",
        offerId: "00000000-0000-0000-0000-000000000002",
        status: "active",
        providerUpdatedAt: "2026-08-05T00:00:00Z",
        cancelAtPeriodEnd: false,
      }),
    ).rejects.toMatchObject({ details: { reason: "blocking_subscription_conflict" } });
    expect(query).toHaveBeenCalledTimes(1);
    expect(query.mock.calls[0]?.[0]).toContain("bursar.upsert_billing_subscription");
  });
  it("preserves absent diagnostics and removes NUL characters", () => {
    expect(optionalBoundedDiagnosticMessage(null)).toBeNull();
    expect(boundedDiagnosticMessage("  failed\0message  ")).toBe("failed\uFFFDmessage");
  });

  it("returns lifecycle RPC acknowledgements", async () => {
    const query = vi
      .fn()
      .mockResolvedValueOnce([{ completed: true }])
      .mockResolvedValueOnce([{ failed: false }]);
    const repository = new BillingEventRepository(query);

    await expect(repository.complete("stripe", "evt_repository", CLAIM_TOKEN)).resolves.toBe(true);
    await expect(repository.fail("stripe", "evt_repository", CLAIM_TOKEN, "failed")).resolves.toBe(
      false,
    );
  });

  it("fails closed when a lifecycle mutation returns no result", async () => {
    const repository = new BillingEventRepository(vi.fn().mockResolvedValue([]));

    await expect(
      repository.claim("stripe", "evt_missing", "invoice.paid", "{}"),
    ).rejects.toMatchObject({
      name: StoreError.name,
      indeterminate: true,
    });
    await expect(repository.complete("stripe", "evt_missing", CLAIM_TOKEN)).rejects.toMatchObject({
      name: StoreError.name,
      indeterminate: true,
    });
  });

  it.each([
    ["claimed", BILLING_EVENT_ID, null],
    ["busy", BILLING_EVENT_ID, CLAIM_TOKEN],
    ["duplicate", null, null],
    ["invalid_request", BILLING_EVENT_ID, null],
    ["idempotency_conflict", null, null],
    ["max_retries_exceeded", null, null],
  ])("rejects inconsistent identifiers for a %s claim", async (result, event_id, claim_token) => {
    const repository = new BillingEventRepository(
      vi.fn().mockResolvedValue([{ result, event_id, claim_token }]),
    );
    await expect(
      repository.claim("stripe", "evt_malformed", "invoice.paid", "{}"),
    ).rejects.toMatchObject({
      name: StoreError.name,
      indeterminate: true,
    });
  });

  it("calls and validates the canonical eight-argument entitlement RPC", async () => {
    const query = vi.fn().mockResolvedValue([{ outcome: "applied" }]);
    const repository = new BillingSubscriptionRepository(query);

    await expect(
      repository.reconcileEntitlement(
        "00000000-0000-0000-0000-000000000001",
        "00000000-0000-0000-0000-000000000002",
        BILLING_EVENT_ID,
        "active",
        "2026-08-05T00:00:00Z",
        null,
        true,
        "subscription_active",
      ),
    ).resolves.toBe("applied");
    expect(query).toHaveBeenCalledOnce();
    expect(query.mock.calls[0]?.[0]).toContain("reconcile_subscription_entitlement");
    expect(query.mock.calls[0]?.[1]).toHaveLength(8);

    query.mockResolvedValueOnce([{ outcome: "unexpected" }]);
    await expect(
      repository.reconcileEntitlement(
        "00000000-0000-0000-0000-000000000001",
        "00000000-0000-0000-0000-000000000002",
        BILLING_EVENT_ID,
        "active",
        "2026-08-05T00:00:00Z",
        null,
        true,
        "subscription_active",
      ),
    ).rejects.toMatchObject({ name: StoreError.name, indeterminate: true });
  });
});

describe("subscription plan-change provisioning", () => {
  it("binds the checkout customer once and records any existing subscription conflict", async () => {
    const store = testStore({
      getBillingSubscription: vi.fn().mockResolvedValue(null),
      getBillingCustomer: vi.fn().mockResolvedValue("user-1"),
      upsertBillingCustomer: vi.fn(),
      getUserSubscriptions: vi.fn().mockResolvedValue([
        { provider: "stripe", providerSubscriptionId: "old", status: "expired" },
        { provider: "stripe", providerSubscriptionId: "winner", status: "past_due" },
      ]),
      recordSubscriptionConflict: vi.fn(),
    });
    const handler = new BillingEventHandlers(store).getHandler(
      BillingEventType.CHECKOUT_COMPLETED,
    )!;
    await expect(
      handler({
        ...event("evt_checkout", BillingEventType.CHECKOUT_COMPLETED),
        customer: { providerCustomerId: "cus_1", email: "user@example.test" },
        subscription: { providerSubscriptionId: "loser", status: "active" },
      }),
    ).resolves.toEqual({ handled: false, error: "subscription_conflict" });
    expect(store.upsertBillingCustomer).toHaveBeenCalledExactlyOnceWith(
      "stripe",
      "cus_1",
      "user-1",
      "user@example.test",
    );
    expect(store.recordSubscriptionConflict).toHaveBeenCalledExactlyOnceWith({
      userId: "user-1",
      provider: "stripe",
      duplicateSubscriptionId: "loser",
      existingSubscriptionId: "winner",
      eventId: "evt_checkout",
      metadata: {},
    });
  });

  it.each([true, false])(
    "only classifies the atomic blocking-subscription conflict: %s",
    async (blocking) => {
      const winner = {
        userId: "user-1",
        provider: "stripe",
        providerSubscriptionId: "winner",
        status: "active" as const,
      };
      const conflict = new StoreError("upsert failed", {
        details: blocking ? { reason: "blocking_subscription_conflict" } : { sqlState: "23505" },
      });
      const recordSubscriptionConflict = vi.fn();
      const handlers = new BillingEventHandlers(
        testStore({
          getBillingSubscription: vi.fn().mockResolvedValue(null),
          getUserSubscriptions: vi.fn().mockResolvedValueOnce([]).mockResolvedValue([winner]),
          resolveBillingOffer: vi
            .fn()
            .mockResolvedValue({ offerId: "offer", offerKey: "pro", plan: "pro" }),
          upsertBillingSubscription: vi.fn().mockRejectedValue(conflict),
          recordSubscriptionConflict,
        }),
      );
      const handler = handlers.getHandler(BillingEventType.SUBSCRIPTION_CREATED)!;
      const input: BillingEvent = {
        ...event("evt_race", BillingEventType.SUBSCRIPTION_CREATED),
        accountId: "user-1",
        subscription: {
          providerSubscriptionId: "loser",
          status: "active",
          refs: { priceId: "price" },
        },
      };
      if (blocking) {
        await expect(handler(input)).resolves.toEqual({
          handled: false,
          error: "subscription_conflict",
        });
        expect(recordSubscriptionConflict).toHaveBeenCalledWith(
          expect.objectContaining({
            existingSubscriptionId: "winner",
            duplicateSubscriptionId: "loser",
          }),
        );
      } else {
        await expect(handler(input)).rejects.toBe(conflict);
        expect(recordSubscriptionConflict).not.toHaveBeenCalled();
      }
    },
  );
  it("reconciles terminal creation through the atomic entitlement boundary", async () => {
    const reconcileSubscriptionEntitlement = vi.fn().mockResolvedValue("revoked");
    const upsertBillingSubscription = vi.fn().mockResolvedValue(undefined);
    const persisted = {
      userId: "user-1",
      provider: "stripe",
      providerSubscriptionId: "sub-terminal",
      subscriptionId: "00000000-0000-0000-0000-000000000001",
      offerId: "00000000-0000-0000-0000-000000000010",
      offerKey: "pro_monthly",
      plan: "pro",
      status: "canceled" as const,
      providerUpdatedAt: "2026-08-05T00:00:00.000Z",
      cancelAtPeriodEnd: true,
    };
    const handlers = new BillingEventHandlers(
      testStore({
        getBillingSubscription: vi.fn().mockResolvedValue(persisted),
        getUserSubscriptions: vi.fn().mockResolvedValue([]),
        upsertBillingSubscription,
        reconcileSubscriptionEntitlement,
      }),
      {
        provisioning: {
          getUserPlan: vi.fn(),
          setUserPlan: vi.fn(),
          unsetUserPlan: vi.fn(),
        },
      },
    );

    const handler = handlers.getHandler(BillingEventType.SUBSCRIPTION_CREATED);
    await expect(
      handler?.({
        provider: "stripe",
        eventId: "evt_terminal_created",
        eventType: BillingEventType.SUBSCRIPTION_CREATED,
        occurredAt: "2026-08-05T00:00:00Z",
        accountId: "user-1",
        billingEventId: BILLING_EVENT_ID,
        subscription: {
          providerSubscriptionId: "sub-terminal",
          status: "canceled",
        },
      }),
    ).resolves.toMatchObject({ handled: true, action: "subscription_created" });
    expect(upsertBillingSubscription).toHaveBeenCalledOnce();
    expect(reconcileSubscriptionEntitlement).toHaveBeenCalledWith(
      "user-1",
      "00000000-0000-0000-0000-000000000001",
      BILLING_EVENT_ID,
      "canceled",
      "2026-08-05T00:00:00Z",
      null,
      true,
      "subscription_canceled",
    );
  });

  it("suppresses cycle grants and callbacks for a stale renewal", async () => {
    const store = claimedStore();
    const callback = vi.fn().mockResolvedValue(undefined);
    const grant = vi.fn();
    Object.assign(store, {
      getBillingSubscription: vi.fn().mockResolvedValue({
        userId: "user-1",
        provider: "stripe",
        providerSubscriptionId: "sub-stale",
        subscriptionId: "00000000-0000-0000-0000-000000000002",
        offerId: "00000000-0000-0000-0000-000000000010",
        offerKey: "cycle_monthly",
        plan: "pro",
        status: "active",
        providerUpdatedAt: "2026-08-06T00:00:00.000Z",
        cancelAtPeriodEnd: false,
      }),
      resolveBillingOffer: vi.fn().mockResolvedValue({
        offerId: "00000000-0000-0000-0000-000000000010",
        offerKey: "cycle_monthly",
        plan: "pro",
        interval: "month",
        intervalCount: 1,
        grant: { mode: "cycle_grant", credits: new Decimal("10") },
      }),
      upsertBillingSubscription: vi.fn().mockResolvedValue(undefined),
      reconcileSubscriptionEntitlement: vi.fn().mockResolvedValue("stale"),
      grantBillingCredit: grant,
    });
    const processor = new BillingEventProcessor(testStore(store), {
      provisioning: {
        getUserPlan: vi.fn(),
        setUserPlan: vi.fn(),
        unsetUserPlan: vi.fn(),
      },
      eventHandlers: { [BillingEventType.SUBSCRIPTION_RENEWED]: callback },
    });

    await expect(
      processor.ingestBillingEvent({
        provider: "stripe",
        eventId: "evt-stale",
        eventType: BillingEventType.SUBSCRIPTION_RENEWED,
        occurredAt: "2026-08-05T00:00:00Z",
        accountId: "user-1",
        subscription: {
          providerSubscriptionId: "sub-stale",
          status: "active",
          refs: { priceId: "price-cycle" },
        },
      }),
    ).resolves.toEqual({ handled: true, action: "stale_subscription_event" });
    expect(grant).not.toHaveBeenCalled();
    expect(callback).not.toHaveBeenCalled();
    expect(store.completeBillingEvent).toHaveBeenCalledOnce();
  });

  it("records a stale subscription payment without changing the subscription", async () => {
    const store = claimedStore();
    const updateCheckoutIntent = vi.fn().mockResolvedValue(undefined);
    const upsertBillingInvoice = vi.fn().mockResolvedValue(undefined);
    const callback = vi.fn().mockResolvedValue(undefined);
    Object.assign(store, {
      getBillingSubscription: vi.fn().mockResolvedValue({
        userId: "user-1",
        provider: "stripe",
        providerSubscriptionId: "sub-stale-payment",
        subscriptionId: "00000000-0000-0000-0000-000000000002",
        offerId: "00000000-0000-0000-0000-000000000010",
        offerKey: "pro_monthly",
        plan: "pro",
        status: "active",
        providerUpdatedAt: "2026-08-06T00:00:00.000Z",
        cancelAtPeriodEnd: false,
      }),
      resolveBillingOffer: vi.fn().mockResolvedValue({
        offerId: "00000000-0000-0000-0000-000000000010",
        offerKey: "pro_monthly",
        plan: "pro",
        interval: "month",
        intervalCount: 1,
      }),
      upsertBillingPayment: vi.fn().mockResolvedValue("payment-1"),
      getBillingPayment: vi
        .fn()
        .mockResolvedValue({ status: "succeeded", providerUpdatedAt: "2026-08-05T00:00:00Z" }),
      upsertBillingSubscription: vi.fn().mockResolvedValue(undefined),
      reconcileSubscriptionEntitlement: vi.fn().mockResolvedValue("stale"),
      updateCheckoutIntent,
      upsertBillingInvoice,
    });
    const processor = new BillingEventProcessor(testStore(store), {
      provisioning: {
        getUserPlan: vi.fn(),
        setUserPlan: vi.fn(),
        unsetUserPlan: vi.fn(),
      },
      eventHandlers: { [BillingEventType.PAYMENT_SUCCEEDED]: callback },
    });

    await expect(
      processor.ingestBillingEvent({
        provider: "stripe",
        eventId: "evt-stale-payment",
        eventType: BillingEventType.PAYMENT_SUCCEEDED,
        occurredAt: "2026-08-05T00:00:00Z",
        accountId: "user-1",
        metadata: {
          checkout_intent_id: "00000000-0000-0000-0000-000000000020",
        },
        subscription: {
          providerSubscriptionId: "sub-stale-payment",
          status: "active",
          refs: { priceId: "price-pro" },
        },
        payment: {
          providerPaymentId: "pay-stale",
          amountMinor: 1000,
          taxMinor: 180,
          currency: "USD",
          purpose: "subscription",
          status: "succeeded",
        },
      }),
    ).resolves.toEqual({ handled: true, action: "payment_succeeded" });
    expect(updateCheckoutIntent).toHaveBeenCalled();
    expect(upsertBillingInvoice).toHaveBeenCalledWith(
      expect.objectContaining({ amountPaidMinor: 1180, amountDueMinor: 1180 }),
    );
    expect(callback).toHaveBeenCalled();
  });

  it("captures the allowance anchor before advancing the durable change", async () => {
    const anchor = new Date("2026-07-01T00:00:00.000Z");
    const updateBillingSubscriptionChange = vi.fn().mockResolvedValue(undefined);
    const upsertBillingSubscription = vi.fn().mockResolvedValue(undefined);
    const reconcileSubscriptionEntitlement = vi.fn().mockResolvedValue("applied");
    const getUserPlan = vi.fn().mockResolvedValue({ planAssignedAt: anchor });
    const store = {
      getBillingSubscription: vi.fn().mockResolvedValue({
        userId: "user-1",
        provider: "dodo",
        providerSubscriptionId: "sub-1",
        subscriptionId: "00000000-0000-0000-0000-000000000011",
        offerId: "00000000-0000-0000-0000-000000000012",
        offerKey: "monk_monthly",
        plan: "monk",
        status: "active",
        providerUpdatedAt: "2026-08-04T00:00:00.000Z",
        cancelAtPeriodEnd: false,
      }),
      resolveBillingOffer: vi.fn().mockResolvedValue({
        offerId: "00000000-0000-0000-0000-000000000013",
        offerKey: "sage_monthly",
        plan: "sage",
      }),
      getOpenBillingSubscriptionChange: vi.fn().mockResolvedValue({ id: "change-1" }),
      updateBillingSubscriptionChange,
      upsertBillingSubscription,
      reconcileSubscriptionEntitlement,
    };

    const handlers = new BillingEventHandlers(testStore(store), {
      autoSelectEntitlementSource: false,
      provisioning: {
        getUserPlan,
        setUserPlan: vi.fn(),
        unsetUserPlan: vi.fn(),
      },
    });

    const handler = handlers.getHandler(BillingEventType.SUBSCRIPTION_PLAN_CHANGED);
    await handler?.({
      provider: "dodo",
      eventId: "evt_plan_change_with_pending",
      eventType: BillingEventType.SUBSCRIPTION_PLAN_CHANGED,
      occurredAt: "2026-08-05T00:00:00Z",
      accountId: "user-1",
      billingEventId: BILLING_EVENT_ID,
      subscription: {
        providerSubscriptionId: "sub-1",
        status: "active",
        refs: { productId: "product-sage" },
      },
    });

    expect(getUserPlan).toHaveBeenCalledTimes(1);
    expect(getUserPlan.mock.invocationCallOrder[0]).toBeLessThan(
      upsertBillingSubscription.mock.invocationCallOrder[0]!,
    );
    expect(upsertBillingSubscription.mock.invocationCallOrder[0]).toBeLessThan(
      reconcileSubscriptionEntitlement.mock.invocationCallOrder[0]!,
    );
    expect(reconcileSubscriptionEntitlement.mock.invocationCallOrder[0]).toBeLessThan(
      updateBillingSubscriptionChange.mock.invocationCallOrder[0]!,
    );
    expect(reconcileSubscriptionEntitlement).toHaveBeenCalledWith(
      "user-1",
      "00000000-0000-0000-0000-000000000011",
      BILLING_EVENT_ID,
      "active",
      "2026-08-05T00:00:00Z",
      anchor,
      false,
      "subscription_active",
    );
  });

  it("still versions plan changes when automatic entitlement is disabled", async () => {
    const reconcileSubscriptionEntitlement = vi.fn().mockResolvedValue("preserved");
    const store = {
      getBillingSubscription: vi.fn().mockResolvedValue({
        userId: "user-1",
        provider: "dodo",
        providerSubscriptionId: "sub-1",
        subscriptionId: "00000000-0000-0000-0000-000000000011",
        offerId: "00000000-0000-0000-0000-000000000012",
        offerKey: "monk_monthly",
        plan: "monk",
        status: "active",
        providerUpdatedAt: "2026-08-04T00:00:00.000Z",
        cancelAtPeriodEnd: false,
      }),
      resolveBillingOffer: vi.fn().mockResolvedValue({
        offerId: "00000000-0000-0000-0000-000000000013",
        offerKey: "sage_monthly",
        plan: "sage",
      }),
      getOpenBillingSubscriptionChange: vi.fn().mockResolvedValue(null),
      upsertBillingSubscription: vi.fn().mockResolvedValue(undefined),
      reconcileSubscriptionEntitlement,
    };

    const handlers = new BillingEventHandlers(testStore(store), {
      autoSelectEntitlementSource: false,
      provisioning: {
        getUserPlan: vi.fn().mockResolvedValue(null),
        setUserPlan: vi.fn(),
        unsetUserPlan: vi.fn(),
      },
    });

    const handler = handlers.getHandler(BillingEventType.SUBSCRIPTION_PLAN_CHANGED);
    await handler?.({
      provider: "dodo",
      eventId: "evt_plan_change",
      eventType: BillingEventType.SUBSCRIPTION_PLAN_CHANGED,
      occurredAt: "2026-08-05T00:00:00Z",
      accountId: "user-1",
      billingEventId: BILLING_EVENT_ID,
      subscription: {
        providerSubscriptionId: "sub-1",
        status: "active",
        periodStart: "2030-01-01T00:00:00.000Z",
        refs: { productId: "product-sage" },
      },
    });

    expect(reconcileSubscriptionEntitlement).toHaveBeenCalledOnce();
    expect(reconcileSubscriptionEntitlement.mock.calls[0]?.[6]).toBe(false);
    expect(reconcileSubscriptionEntitlement.mock.calls[0]?.[5]).toBeNull();
  });
});

describe("customer deletion catalog policy", () => {
  it.each([true, false])("uses the configured terminal plan: %s", async (configured) => {
    const setUserPlan = vi.fn();
    const unsetUserPlan = vi.fn();
    const handlers = new BillingEventHandlers(
      testStore({
        getActiveCatalogDocument: vi.fn().mockResolvedValue({
          version: 1,
          catalog: configured
            ? { default_plan: "free", subscription_end_plan: "free" }
            : { default_plan: "free" },
          plans: { free: { display_name: "Free" } },
        }),
      }),
      { provisioning: { getUserPlan: vi.fn(), setUserPlan, unsetUserPlan } },
    );
    const handler = handlers.getHandler(BillingEventType.CUSTOMER_DELETED);
    await handler?.({
      provider: "stripe",
      eventId: "evt",
      eventType: BillingEventType.CUSTOMER_DELETED,
      occurredAt: "2026-08-05T00:00:00Z",
      accountId: "user-1",
      customer: { providerCustomerId: "cus" },
    });
    if (configured) {
      expect(setUserPlan).toHaveBeenCalledWith("user-1", "free");
      expect(unsetUserPlan).not.toHaveBeenCalled();
    } else {
      expect(unsetUserPlan).toHaveBeenCalledWith("user-1");
      expect(setUserPlan).not.toHaveBeenCalled();
    }
  });
});

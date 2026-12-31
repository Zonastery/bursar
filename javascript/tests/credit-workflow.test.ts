import { Decimal } from "decimal.js";
import { PricingDecimal } from "../src/pricing-decimal.js";
import { describe, expect, it, vi } from "vitest";

import { CreditsService, type CreditsServiceOptions } from "../src/credits/service.js";
import { CreditEventEmitter } from "../src/credits/events.js";
import type { CreditStore } from "../src/credits/store.js";
import type { PricingEngine } from "../src/engine.js";
import type { DeductionResult, LeaseResult } from "../src/credits/types/index.js";
import {
  InsufficientCreditsError,
  LeaseExpiredError,
  LeaseNotFoundError,
  OperationNotAllowedError,
  QuotaExceededError,
  StoreError,
} from "../src/errors.js";

type LeaseSuccess = Extract<LeaseResult, { error: null }>;
type DeductionSuccess = Extract<DeductionResult, { error: null }>;

const leaseResult = (overrides: Partial<LeaseSuccess> = {}): LeaseSuccess => ({
  leaseId: "lease-1",
  userId: "user-1",
  amount: new Decimal(10),
  available: new Decimal(90),
  reservedTotal: new Decimal(10),
  minimumBalance: new Decimal(0),
  billingMode: "strict",
  expiresAt: new Date(Date.now() + 60_000).toISOString(),
  error: null,
  ...overrides,
});

const deductionResult = (overrides: Partial<DeductionSuccess> = {}): DeductionSuccess => ({
  entryId: "entry-1",
  usageChargeId: "usage-1",
  userId: "user-1",
  amount: new Decimal(8),
  allowanceConsumed: new Decimal(0),
  balanceAfter: new Decimal(92),
  idempotent: false,
  error: null,
  bucketBreakdown: null,
  ...overrides,
});

function makeService(store: Partial<CreditStore>, options?: CreditsServiceOptions) {
  // SAFETY: Each test fixture implements the CreditStore methods exercised by its scenario.
  const testStore = store as CreditStore;
  return new CreditsService(testStore, { options });
}

function testCreditStore<TStore>(store: TStore): CreditStore {
  // SAFETY: Each fixture implements only the CreditStore methods used by its scenario.
  return store as CreditStore;
}

function testPricingEngine<TEngine>(engine: TEngine): PricingEngine {
  // SAFETY: Each fixture implements only the PricingEngine methods used by its scenario.
  return engine as PricingEngine;
}

describe("credit lease workflow", () => {
  it("signals raw, team, and net usage crossings from their committed balances", async () => {
    const onTrigger = vi.fn();
    const store = testCreditStore({
      getUserPlan: vi.fn().mockResolvedValue({ planId: null, catalogVersion: null }),
      addCredits: vi.fn().mockResolvedValue({
        entryId: "entry",
        amount: new Decimal(-2),
        newBalance: new Decimal(9),
        idempotent: false,
      }),
      deductTeam: vi.fn().mockResolvedValue({
        error: null,
        amount: new Decimal(2),
        teamBalanceAfter: new Decimal(9),
        idempotent: false,
      }),
      deductWithAllowance: vi.fn().mockResolvedValue(
        deductionResult({
          amount: new Decimal(2),
          allowanceConsumed: new Decimal(3),
          balanceAfter: new Decimal(9),
        }),
      ),
    });
    const engine = testPricingEngine({
      calculate: vi.fn().mockReturnValue({ total: new Decimal(5) }),
    });
    const service = new CreditsService(store, {
      engine,
      options: {
        lowBalance: { thresholds: ["10"], onTrigger },
      },
    });
    await service.deductCredits("user", "2", { idempotencyKey: "raw" });
    await service.deductTeam("team", "user", { operation: "usage" }, { idempotencyKey: "team" });
    await service.deduct("user", { operation: "usage" }, { idempotencyKey: "usage" });
    expect(onTrigger).toHaveBeenCalledTimes(3);
    expect(onTrigger.mock.calls[1]?.[0].data.teamId).toBe("team");
  });

  it("only loads quota notifications while there are quota listeners", async () => {
    const listQuotaEvents = vi.fn().mockResolvedValue([]);
    const store = testCreditStore({
      getUserPlan: vi.fn().mockResolvedValue({ planId: null, catalogVersion: null }),
      createLease: vi.fn().mockResolvedValue(leaseResult()),
      deductWithAllowance: vi.fn().mockResolvedValue(deductionResult()),
      listQuotaEvents,
    });
    const engine = testPricingEngine({
      calculate: vi.fn().mockReturnValue({ total: new Decimal(1) }),
    });
    const withoutEmitter = new CreditsService(store, { engine });
    await withoutEmitter.reserve("user-1", new Decimal(1), { idempotencyKey: "reserve" });
    await withoutEmitter.deduct("user-1", { operation: "usage" }, { idempotencyKey: "charge" });
    expect(listQuotaEvents).not.toHaveBeenCalled();

    const emitter = new CreditEventEmitter();
    const withEmitter = new CreditsService(store, { engine, emitter });
    emitter.on("credits.deducted", vi.fn());
    await withEmitter.deduct("user-1", { operation: "usage" }, { idempotencyKey: "unobserved" });
    expect(listQuotaEvents).not.toHaveBeenCalled();
    emitter.on("credits.quota_threshold", vi.fn());
    await withEmitter.reserve("user-1", new Decimal(1), { idempotencyKey: "reserve" });
    await withEmitter.deduct("user-1", { operation: "usage" }, { idempotencyKey: "charge" });
    emitter.clearType("credits.quota_threshold");
    await withEmitter.deduct("user-1", { operation: "usage" }, { idempotencyKey: "after" });
    expect(listQuotaEvents).toHaveBeenCalledTimes(2);
  });

  it.each(["deduct", "reserve", "recordUsage", "deductTeam"] as const)(
    "maps %s idempotency conflicts to a public conflict error",
    async (method) => {
      const failure = vi.fn().mockResolvedValue({ error: "idempotency_conflict" });
      const service = new CreditsService(
        testCreditStore({
          getUserPlan: vi.fn().mockResolvedValue({ planId: null, catalogVersion: null }),
          deductWithAllowance: failure,
          createLease: failure,
          recordUsage: failure,
          deductTeam: failure,
        }),
        {
          engine: testPricingEngine({
            calculate: vi.fn().mockReturnValue({ total: new Decimal(1) }),
          }),
        },
      );
      const metrics = { operation: "completion" };
      const options = { idempotencyKey: "same-key" };
      const promise =
        method === "deduct"
          ? service.deduct("user", metrics, options)
          : method === "reserve"
            ? service.reserve("user", metrics, options)
            : method === "recordUsage"
              ? service.recordUsage("user", metrics, options)
              : service.deductTeam("team", "user", metrics, options);
      await expect(promise).rejects.toMatchObject({
        name: "IdempotencyConflictError",
        code: "IDEMPOTENCY_CONFLICT",
        category: "conflict",
      });
    },
  );

  it.each([
    ["not_team_member", OperationNotAllowedError, "forbidden"],
    ["insufficient_credits", InsufficientCreditsError, "payment_required"],
    ["unexpected", StoreError, "unavailable"],
  ] as const)("maps team %s to its real public category", async (code, type, category) => {
    const service = new CreditsService(
      testCreditStore({
        getUserPlan: vi.fn().mockResolvedValue({ planId: null, catalogVersion: null }),
        deductTeam: vi.fn().mockResolvedValue({ error: code }),
      }),
      {
        engine: testPricingEngine({
          calculate: vi.fn().mockReturnValue({ total: new Decimal(1) }),
        }),
      },
    );
    try {
      await service.deductTeam(
        "team",
        "user",
        { operation: "completion" },
        { idempotencyKey: "key" },
      );
      throw new Error("expected team deduction to fail");
    } catch (error) {
      expect(error).toBeInstanceOf(type);
      expect(error).toHaveProperty("category", category);
    }
  });

  it("canonicalizes team pricing metadata without losing exact measures or dimension types", async () => {
    const deductTeam = vi.fn().mockResolvedValue({
      error: null,
      amount: new Decimal(0),
      teamBalanceAfter: new Decimal(0),
      idempotent: false,
    });
    const service = new CreditsService(
      testCreditStore({
        getUserPlan: vi.fn().mockResolvedValue({ planId: null, catalogVersion: null }),
        deductTeam,
      }),
      {
        engine: testPricingEngine({
          calculate: vi.fn().mockReturnValue({ total: new Decimal(0) }),
        }),
      },
    );
    await service.deductTeam(
      "team",
      "user",
      {
        operation: "completion",
        measures: {
          large: "9007199254740993.000",
          fraction: "1.2300",
          zero: "-0",
        },
        dimensions: {
          enabled: true,
          label: "true",
          amount: new Decimal("2.500"),
        },
      },
      {
        idempotencyKey: "key",
        metadata: {
          operation: "spoof",
          breakdownTotal: "spoof",
          traceId: "0123456789abcdef0123456789abcdef",
        },
      },
    );
    expect(deductTeam).toHaveBeenCalledWith(
      "team",
      "user",
      expect.any(Decimal),
      expect.objectContaining({
        metadata: {
          operation: "completion",
          measures: { large: "9007199254740993", fraction: "1.23", zero: "0" },
          dimensions: { enabled: true, label: "true", amount: "2.5" },
          breakdownTotal: "0.000000",
          traceId: "0123456789abcdef0123456789abcdef",
        },
      }),
    );
  });

  it("rejects oversized expanded team measures before serializing them", async () => {
    const deductTeam = vi.fn();
    const service = new CreditsService(
      testCreditStore({
        getUserPlan: vi.fn().mockResolvedValue({ planId: null }),
        deductTeam,
      }),
      {
        engine: testPricingEngine({
          calculate: vi.fn().mockReturnValue({ total: new Decimal(0) }),
        }),
      },
    );
    await expect(
      service.deductTeam(
        "team",
        "user",
        {
          operation: "completion",
          measures: { tokens: "1e100000000" },
        },
        { idempotencyKey: "key" },
      ),
    ).rejects.toThrow("exceeds 16 KiB");
    expect(deductTeam).not.toHaveBeenCalled();
  });

  it("records externally billed usage without another debit", async () => {
    const recordUsage = vi.fn().mockResolvedValue({
      usageId: "usage-1",
      userId: "user-1",
      requested: new Decimal(12),
      idempotent: false,
      error: null,
    });
    const engine = {
      calculate: vi.fn().mockReturnValue({ total: new Decimal(12) }),
    };
    // SAFETY: This fixture supplies the store and engine methods used by recordUsage.
    const testStore = testCreditStore({
      getUserPlan: vi.fn().mockResolvedValue({ rateCard: "standard" }),
      recordUsage,
    });
    // SAFETY: The pricing fixture returns the exact breakdown shape this scenario exercises.
    const testEngine = testPricingEngine(engine);
    const service = new CreditsService(testStore, { engine: testEngine });

    const result = await service.recordUsage(
      "user-1",
      {
        operation: "external_inference",
        measures: { calls: 1 },
        dimensions: { model: "linkup" },
      },
      {
        idempotencyKey: "external:usage:1",
        metadata: { providerRequestId: "request-1" },
      },
    );

    expect(result.usageId).toBe("usage-1");
    expect(recordUsage).toHaveBeenCalledWith(
      "user-1",
      "external_inference",
      new Decimal(12),
      expect.objectContaining({
        idempotencyKey: "external:usage:1",
        metadata: expect.objectContaining({
          providerRequestId: "request-1",
          breakdownTotal: "12.000000",
        }),
      }),
    );
  });

  it("uses one plan snapshot for reservation policy and metric pricing", async () => {
    const getUserPlan = vi.fn().mockResolvedValue({
      planId: null,
      catalogVersion: null,
      rateCard: undefined,
    });
    const createLease = vi.fn().mockResolvedValue(leaseResult());
    const engine = testPricingEngine({
      calculate: vi.fn().mockReturnValue({ total: new Decimal(10) }),
    });
    const service = new CreditsService(
      testCreditStore({
        getUserPlan,
        createLease,
        listQuotaEvents: vi.fn().mockResolvedValue([]),
      }),
      { engine },
    );
    await service.reserve(
      "user-1",
      { operation: "completion" },
      { idempotencyKey: "single-plan-snapshot" },
    );
    expect(getUserPlan).toHaveBeenCalledOnce();
    expect(createLease).toHaveBeenCalledOnce();
  });

  it("uses an explicit monetary minimum while retaining estimated quota measures", async () => {
    const createLease = vi.fn().mockResolvedValue(leaseResult());
    const engine = testPricingEngine({
      calculate: vi.fn().mockReturnValue({ total: new Decimal(2) }),
    });
    const service = new CreditsService(
      testCreditStore({
        getUserPlan: vi.fn().mockResolvedValue({ planId: null }),
        createLease,
        listQuotaEvents: vi.fn().mockResolvedValue([]),
      }),
      { engine },
    );
    const metrics = {
      operation: "completion",
      measures: { input_tokens: 100, provider_cost_usd_micros: 0 },
    };
    await service.reserve("user-1", metrics, { idempotencyKey: "minimum", estimatedAmount: "5" });
    expect(createLease.mock.calls[0]![1].toString()).toBe("5");
    expect(createLease.mock.calls[0]![3].measures.input_tokens).toBe("100");
    await service.reserve("user-1", metrics, { idempotencyKey: "below", estimatedAmount: "1" });
    expect(createLease.mock.calls[1]![1].toString()).toBe("2");
    await expect(
      service.reserve("user-1", metrics, { idempotencyKey: "bad", estimatedAmount: "-1" }),
    ).rejects.toThrow(/non-negative/);
  });

  it("rejects a reservation whose metrics name a different operation", async () => {
    const createLease = vi.fn();
    const service = makeService({ createLease });
    await expect(
      service.reserve(
        "user-1",
        { operation: "completion" },
        {
          operationType: "export",
          idempotencyKey: "mismatched-operation",
        },
      ),
    ).rejects.toThrow(/operationType must match/);
    expect(createLease).not.toHaveBeenCalled();
  });

  it("preserves a raw decimal string under host exponent limits", async () => {
    const createLease = vi.fn().mockResolvedValue(leaseResult());
    const service = makeService({
      getUserPlan: vi.fn().mockResolvedValue({ planId: null }),
      createLease,
      listQuotaEvents: vi.fn().mockResolvedValue([]),
    });
    const minE = Decimal.minE;
    const maxE = Decimal.maxE;
    try {
      Decimal.set({ minE: -2, maxE: 2 });
      await service.reserve("user-1", "0.000001", {
        idempotencyKey: "raw-small",
      });
      expect(createLease.mock.calls[0]?.[1].toFixed(6)).toBe("0.000001");
    } finally {
      Decimal.set({ minE, maxE });
    }
  });

  it("accepts signed zero for a zero-cost reservation", async () => {
    const createLease = vi.fn().mockResolvedValue(leaseResult());
    const service = makeService({
      getUserPlan: vi.fn().mockResolvedValue({ planId: null }),
      createLease,
      listQuotaEvents: vi.fn().mockResolvedValue([]),
    });
    await service.reserve("user-1", "-0", { idempotencyKey: "negative-zero" });
    expect(createLease.mock.calls[0]?.[1].isZero()).toBe(true);
    await expect(
      service.reserve("user-1", "-0.0000001", { idempotencyKey: "negative" }),
    ).rejects.toThrow(/non-negative/);
  });

  it("derives overdraft policy from the preset when the user has no plan", async () => {
    const createLease = vi.fn().mockResolvedValue(leaseResult());
    const service = makeService(
      {
        getUserPlan: vi.fn().mockResolvedValue({
          userId: "user-1",
          planId: null,
          planKey: null,
          planLabel: null,
          allowance: null,
          entitlements: {},
          creditPolicy: null,
          admission: null,
        }),
        createLease,
        listQuotaEvents: vi.fn().mockResolvedValue([]),
      },
      { policy: "overdraft", overdraftFloor: new Decimal(-100) },
    );

    await service.reserve("user-1", new Decimal(10), {
      operationType: "usage",
      idempotencyKey: "overdraft-reserve-1",
    });

    expect(createLease).toHaveBeenCalledWith(
      "user-1",
      new PricingDecimal(10),
      "usage",
      expect.objectContaining({
        billingMode: "overdraft",
        floor: new PricingDecimal(-100),
      }),
    );
  });

  it("honors credit-line limits and operation admission from the plan", async () => {
    const createLease = vi.fn().mockResolvedValue(leaseResult());
    const service = makeService({
      getUserPlan: vi.fn().mockResolvedValue({
        userId: "user-1",
        planId: "pro",
        planKey: "pro",
        planLabel: "Pro",
        allowance: null,
        entitlements: {},
        creditPolicy: { type: "credit_line", creditLimit: new Decimal(200) },
        admission: {
          maxInFlight: 5,
          operations: { completion: { maxInFlight: 3 } },
        },
      }),
      createLease,
      listQuotaEvents: vi.fn().mockResolvedValue([]),
    });

    await service.reserve("user-1", new Decimal(10), {
      operationType: "completion",
      ttl: 30,
      feature: "chat",
      metadata: { ref: "1" },
      idempotencyKey: "credit-line-reserve-1",
    });

    expect(createLease).toHaveBeenCalledWith(
      "user-1",
      new PricingDecimal(10),
      "completion",
      expect.objectContaining({
        billingMode: "overdraft",
        floor: new Decimal(-200),
        maxConcurrent: 3,
        ttlSeconds: 30,
        feature: "chat",
        region: null,
      }),
    );
  });

  it("raises quota-exceeded on reserve and emits the failure event", async () => {
    const service = makeService({
      getUserPlan: vi.fn().mockResolvedValue({
        userId: "user-1",
        planId: null,
        planKey: null,
        planLabel: null,
        allowance: null,
        entitlements: {},
        creditPolicy: null,
        admission: null,
      }),
      createLease: vi.fn().mockResolvedValue({ error: "quota_exceeded" }),
      listQuotaEvents: vi.fn().mockResolvedValue([{ eventType: "blocked", quotaKey: "tokens" }]),
    });

    await expect(
      service.reserve("user-1", new Decimal(10), {
        idempotencyKey: "quota-reserve-1",
      }),
    ).rejects.toThrow(QuotaExceededError);
  });

  it("does not lose a committed reservation when quota event lookup fails", async () => {
    const service = makeService({
      getUserPlan: vi.fn().mockResolvedValue({ planId: null }),
      createLease: vi.fn().mockResolvedValue(leaseResult()),
      listQuotaEvents: vi.fn().mockRejectedValue(new Error("quota events unavailable")),
    });

    await expect(
      service.reserve("user-1", new Decimal(10), {
        idempotencyKey: "quota-events-unavailable",
      }),
    ).resolves.toMatchObject({ leaseId: "lease-1" });
  });

  it("preserves a quota rejection when quota event lookup fails", async () => {
    const service = makeService({
      getUserPlan: vi.fn().mockResolvedValue({ planId: null }),
      createLease: vi.fn().mockResolvedValue({ error: "quota_exceeded" }),
      listQuotaEvents: vi.fn().mockRejectedValue(new Error("quota events unavailable")),
    });

    await expect(
      service.reserve("user-1", new Decimal(10), {
        idempotencyKey: "quota-rejection",
      }),
    ).rejects.toBeInstanceOf(QuotaExceededError);
  });

  it("records usage metadata on settle with metrics", async () => {
    const config = {
      version: 1,
      pricing: {
        operations: {
          completion: {
            measures: { input_tokens: { unit: "token" } },
            dimensions: {
              model: { type: "string" },
              region: { type: "string" },
            },
          },
        },
        rate_cards: {
          standard: {
            operations: {
              completion: {
                rules: [
                  {
                    when: { model: { op: "prefix", value: "gpt-" } },
                    charge: {
                      type: "per_unit",
                      measure: "input_tokens",
                      rate: "2.000000",
                    },
                  },
                ],
                unmatched: { action: "reject" },
              },
            },
          },
        },
      },
      credits: {
        buckets: { purchased: { priority: 20 } },
        default_bucket: "purchased",
        policies: { prepaid: { type: "prepaid" } },
      },
    };
    const settleLease = vi.fn().mockResolvedValue(deductionResult({ idempotent: true }));
    // SAFETY: This fixture supplies the store methods used by settle.
    const testStore = testCreditStore({
      getLeasePricingContext: vi.fn().mockResolvedValue({
        catalogVersion: 1,
        operationType: "completion",
        rateCard: null,
        planKey: null,
      }),
      getCatalogRevision: vi.fn().mockResolvedValue({ config }),
      settleLease,
      listQuotaEvents: vi.fn().mockResolvedValue([]),
    });
    const service = new CreditsService(testStore);

    await expect(
      service.settle("user-1", "lease-1", new Decimal(1), {
        idempotencyKey: " ",
      }),
    ).rejects.toThrow(/idempotencyKey/);

    await service.settle(
      "user-1",
      "lease-1",
      {
        operation: "completion",
        measures: { input_tokens: 2 },
        dimensions: { model: "gpt-fast", region: "us-east-1" },
      },
      {
        metadata: { referenceId: "42", dropMe: null },
        idempotencyKey: "settle:key",
      },
    );

    expect(settleLease).toHaveBeenCalledTimes(1);
    const args = settleLease.mock.calls[0];
    if (!args) throw new Error("expected settleLease to be called");
    expect(args[0]).toBe("user-1");
    expect(args[1]).toBe("lease-1");
    expect(args[2].eq(new Decimal(4))).toBe(true);
    expect(args[3]).toEqual(
      expect.objectContaining({
        idempotencyKey: "settle:key",
        region: "us-east-1",
        metadata: expect.objectContaining({
          operation: "completion",
          referenceId: "42",
          breakdownTotal: "4.000000",
          idempotency_key: "settle:key",
        }),
      }),
    );
  });

  it("emits lease-expired on settle of an expired lease", async () => {
    const service = makeService({
      getUserPlan: vi.fn().mockResolvedValue({
        userId: "user-1",
        planId: null,
        planKey: null,
        planLabel: null,
        allowance: null,
        entitlements: {},
        creditPolicy: null,
        admission: null,
      }),
      settleLease: vi.fn().mockResolvedValue({ error: "expired_lease" }),
      listQuotaEvents: vi.fn().mockResolvedValue([]),
    });

    await expect(service.settle("user-1", "lease-1", new Decimal(5))).rejects.toThrow(
      LeaseExpiredError,
    );
  });

  it("releases and renews leased reservations", async () => {
    const renewLease = vi.fn().mockResolvedValue(leaseResult());
    const releaseLease = vi.fn().mockResolvedValue({ released: true, reason: "aborted" });
    const service = makeService({
      getUserPlan: vi.fn().mockResolvedValue({
        userId: "user-1",
        planId: null,
        planKey: null,
        planLabel: null,
        allowance: null,
        entitlements: {},
        creditPolicy: null,
        admission: null,
      }),
      createLease: vi.fn().mockResolvedValue(leaseResult()),
      renewLease,
      releaseLease,
      listQuotaEvents: vi.fn().mockResolvedValue([]),
    });

    const operation = await service.beginBilledOperation("user-1", {
      estimate: new Decimal(10),
      operationKey: "job:43",
    });
    await operation.renew(45);
    await operation.release();

    expect(renewLease).toHaveBeenCalledWith("user-1", "lease-1", 45);
    expect(releaseLease).toHaveBeenCalledWith("user-1", "lease-1");
  });

  it("rejects empty operation keys", async () => {
    const service = makeService({
      getUserPlan: vi.fn().mockResolvedValue({}),
      createLease: vi.fn(),
    });
    await expect(
      service.beginBilledOperation("user-1", {
        estimate: new PricingDecimal(1),
        operationKey: "  ",
      }),
    ).rejects.toThrow(TypeError);
  });

  it("raises on renew of a finalized lease", async () => {
    const service = makeService({
      renewLease: vi.fn().mockResolvedValue({ error: "released_lease" }),
    });
    await expect(service.renew("user-1", "lease-1", 60)).rejects.toThrow(LeaseNotFoundError);
  });

  it("prices and evaluates affordability against the same plan snapshot", async () => {
    const getUserPlan = vi
      .fn()
      .mockResolvedValueOnce({
        planId: "pro",
        rateCard: "pro",
        creditPolicy: { type: "credit_line", creditLimit: new Decimal(20) },
      })
      .mockResolvedValueOnce({ planId: null });
    const calculate = vi.fn().mockReturnValue({ total: new Decimal(18) });
    const service = new CreditsService(
      testCreditStore({
        getUserPlan,
        getAvailable: vi.fn().mockResolvedValue({ available: new Decimal(0) }),
        checkAllowance: vi.fn().mockResolvedValue(null),
      }),
      { engine: testPricingEngine({ calculate }) },
    );

    const metrics = { operation: "completion" };
    await expect(service.canAfford("user-1", metrics)).resolves.toMatchObject({
      affordable: true,
      spendable: new Decimal(20),
      worstCase: new Decimal(18),
    });
    expect(getUserPlan).toHaveBeenCalledOnce();
    expect(calculate).toHaveBeenCalledExactlyOnceWith(metrics, { rateCard: "pro" });
  });

  it("shares plan, funds, allowance, and feature reads across affordability quotes", async () => {
    const getUserPlan = vi
      .fn()
      .mockResolvedValue({ planId: "pro", creditPolicy: { type: "prepaid" } });
    const getAvailable = vi.fn().mockResolvedValue({ available: new Decimal(5) });
    const checkAllowance = vi.fn().mockResolvedValue({ allowanceRemaining: new Decimal(2) });
    const checkFeature = vi.fn().mockResolvedValue({ hasFeature: true });
    const service = makeService({ getUserPlan, getAvailable, checkAllowance, checkFeature });
    const results = await service.canAffordMany("user", [
      { metricsOrAmount: new Decimal(1), options: { feature: "x" } },
      { metricsOrAmount: new Decimal(8), options: { feature: "x" } },
    ]);
    expect(results.map((result) => result.affordable)).toEqual([true, false]);
    expect(getUserPlan).toHaveBeenCalledOnce();
    expect(getAvailable).toHaveBeenCalledOnce();
    expect(checkAllowance).toHaveBeenCalledOnce();
    expect(checkFeature).toHaveBeenCalledOnce();
  });

  it("uses the supplied plan snapshot for feature checks", async () => {
    const checkFeature = vi.fn().mockResolvedValue({ hasFeature: false });
    const service = makeService({
      getAvailable: vi.fn().mockResolvedValue({ available: new Decimal(5) }),
      checkAllowance: vi.fn().mockResolvedValue(null),
      checkFeature,
    });
    const plan = {
      userId: "user",
      planId: "pro",
      planKey: null,
      planLabel: null,
      allowance: null,
      creditPolicy: { type: "prepaid", creditLimit: null },
      admission: null,
      entitlements: { enabled: { value: true }, disabled: { value: false } },
      rateCard: null,
      allowedOperations: [],
      operationAccess: null,
      planAssignedAt: null,
      planAssignmentEndsAt: null,
      assignmentSourceType: null,
      assignmentSourceId: null,
      catalogRevisionPinned: false,
      catalogVersion: null,
    } satisfies Awaited<ReturnType<typeof service.getUserPlan>>;
    const results = await service.canAffordMany(
      "user",
      [
        { metricsOrAmount: new Decimal(1), options: { feature: "enabled" } },
        { metricsOrAmount: new Decimal(1), options: { feature: "disabled" } },
      ],
      plan,
    );
    expect(results.map((result) => result.reason)).toEqual([null, "feature_not_entitled"]);
    expect(checkFeature).not.toHaveBeenCalled();
  });

  it.each([
    {
      balance: "0",
      allowance: "0",
      operation: "completion",
      feature: "tutor_chat",
      expected: false,
    },
    {
      balance: "-1",
      allowance: "1",
      operation: "completion",
      feature: "tutor_chat",
      expected: false,
    },
    {
      balance: "-1",
      allowance: "1.5",
      operation: "completion",
      feature: "tutor_chat",
      expected: true,
    },
    {
      balance: "-1",
      allowance: "0",
      operation: "article_import",
      feature: "article_import",
      expected: true,
    },
    { balance: "-1", allowance: "0", operation: "completion", feature: "other", expected: true },
  ])(
    "uses deferred settlement funds for $operation at $balance + $allowance",
    async ({ balance, allowance, operation, feature, expected }) => {
      const service = makeService({
        getUserPlan: vi.fn().mockResolvedValue({
          planId: "pro",
          creditPolicy: { type: "credit_line", creditLimit: new Decimal(20) },
          admission: {
            maxInFlight: null,
            operations: {},
            deferredSettlement: { completion: "tutor_chat" },
          },
        }),
        getAvailable: vi.fn().mockResolvedValue({ available: new Decimal(balance) }),
        checkAllowance: vi.fn().mockResolvedValue({ allowanceRemaining: new Decimal(allowance) }),
        checkFeature: vi.fn().mockResolvedValue({ hasFeature: true }),
      });
      const result = await service.canAfford("user", new PricingDecimal(0), {
        operationType: operation,
        feature,
      });
      expect(result.affordable).toBe(expected);
      expect(result.reason).toBe(expected ? null : "insufficient_credits");
    },
  );

  it("uses ordinary headroom for mapped operations with a mismatched or missing feature", async () => {
    const service = makeService({
      getUserPlan: vi.fn().mockResolvedValue({
        planId: "pro",
        creditPolicy: { type: "prepaid" },
        admission: {
          maxInFlight: null,
          operations: {},
          deferredSettlement: { completion: "tutor_chat" },
        },
      }),
      getAvailable: vi.fn().mockResolvedValue({ available: new Decimal(-1) }),
      checkAllowance: vi.fn().mockResolvedValue(null),
      checkFeature: vi.fn().mockResolvedValue({ hasFeature: true }),
    });
    for (const feature of [undefined, "other"]) {
      expect(
        (
          await service.canAfford("user", new PricingDecimal(0), {
            operationType: "completion",
            feature,
          })
        ).affordable,
      ).toBe(false);
    }
    expect(
      (await service.canAfford("user", new PricingDecimal(0), { operationType: "article_import" }))
        .affordable,
    ).toBe(true);
  });

  it.each([
    {
      policy: "credit_line",
      balance: "-2",
      allowance: "1",
      amount: "1",
      optedIn: true,
      expected: true,
    },
    {
      policy: "credit_line",
      balance: "-20",
      allowance: "1",
      amount: "1",
      optedIn: true,
      expected: true,
    },
    {
      policy: "credit_line",
      balance: "-21",
      allowance: "1",
      amount: "1",
      optedIn: true,
      expected: false,
    },
    {
      policy: "prepaid",
      balance: "-2",
      allowance: "3",
      amount: "1",
      optedIn: true,
      expected: true,
    },
    {
      policy: "prepaid",
      balance: "-2",
      allowance: "2",
      amount: "1",
      optedIn: true,
      expected: false,
    },
    {
      policy: "prepaid",
      balance: "-2",
      allowance: "2",
      amount: "1",
      optedIn: false,
      expected: false,
    },
  ])(
    "applies the current $policy floor for paid work",
    async ({ policy, balance, allowance, amount, optedIn, expected }) => {
      const service = makeService({
        getUserPlan: vi.fn().mockResolvedValue({
          planId: "pro",
          allowance: {},
          creditPolicy:
            policy === "credit_line"
              ? { type: policy, creditLimit: new Decimal(20) }
              : { type: policy },
          admission: optedIn
            ? {
                maxInFlight: null,
                operations: {},
                deferredSettlement: { completion: "tutor_chat" },
              }
            : null,
        }),
        getAvailable: vi.fn().mockResolvedValue({ available: new Decimal(balance) }),
        checkAllowance: vi.fn().mockResolvedValue({ allowanceRemaining: new Decimal(allowance) }),
      });
      expect((await service.canAfford("user", new PricingDecimal(amount))).affordable).toBe(
        expected,
      );
    },
  );

  it("uses the new plan floor after a plan change", async () => {
    const getUserPlan = vi.fn().mockResolvedValue({
      planId: "line",
      allowance: {},
      creditPolicy: { type: "credit_line", creditLimit: new Decimal(20) },
      admission: {
        maxInFlight: null,
        operations: {},
        deferredSettlement: { completion: "tutor_chat" },
      },
    });
    const service = makeService({
      getUserPlan,
      getAvailable: vi.fn().mockResolvedValue({ available: new Decimal(-2) }),
      checkAllowance: vi.fn().mockResolvedValue({ allowanceRemaining: new Decimal(1) }),
    });
    expect((await service.canAfford("user", new PricingDecimal(1))).affordable).toBe(true);
    getUserPlan.mockResolvedValue({
      planId: "prepaid",
      allowance: {},
      creditPolicy: { type: "prepaid" },
      admission: null,
    });
    expect((await service.canAfford("user", new PricingDecimal(1))).affordable).toBe(false);
  });

  it("keeps the normal zero-cost affordability rule without deferred policy", async () => {
    const service = makeService({
      getUserPlan: vi
        .fn()
        .mockResolvedValue({ planId: "pro", creditPolicy: { type: "prepaid" }, admission: null }),
      getAvailable: vi.fn().mockResolvedValue({ available: new Decimal(-1) }),
      checkAllowance: vi.fn().mockResolvedValue(null),
    });
    expect((await service.canAfford("user", new PricingDecimal(0))).affordable).toBe(false);
  });

  it("reports affordability against available balance", async () => {
    const service = makeService({
      getUserPlan: vi.fn().mockResolvedValue({
        userId: "user-1",
        planId: null,
        planKey: null,
        planLabel: null,
        allowance: null,
        entitlements: {},
        creditPolicy: null,
        admission: null,
      }),
      getAvailable: vi.fn().mockResolvedValue({
        userId: "user-1",
        balance: new PricingDecimal(100),
        reserved: new PricingDecimal(0),
        available: new PricingDecimal(100),
      }),
      checkAllowance: vi.fn().mockResolvedValue(null),
    });

    await expect(service.canAfford("user-1", new PricingDecimal(25))).resolves.toMatchObject({
      affordable: true,
      spendable: new PricingDecimal(100),
    });
    await expect(service.canAfford("user-1", new PricingDecimal(500))).resolves.toMatchObject({
      affordable: false,
      reason: "insufficient_credits",
    });
  });

  it("accounts for entitlement checks and allowance in affordability", async () => {
    const service = makeService({
      getUserPlan: vi.fn().mockResolvedValue({
        userId: "user-1",
        planId: null,
        planKey: null,
        planLabel: null,
        allowance: null,
        entitlements: {},
        creditPolicy: null,
        admission: null,
      }),
      getAvailable: vi.fn().mockResolvedValue({
        userId: "user-1",
        balance: new PricingDecimal(100),
        reserved: new PricingDecimal(0),
        available: new PricingDecimal(100),
      }),
      checkAllowance: vi.fn().mockResolvedValue({
        planId: "none",
        allowanceRemaining: new PricingDecimal(20),
        periodStart: "",
        periodEnd: "",
      }),
      checkFeature: vi.fn().mockResolvedValue({
        userId: "user-1",
        feature: "tutor_chat",
        value: false,
        hasFeature: false,
      }),
    });

    await expect(
      service.canAfford("user-1", new PricingDecimal(25), {
        feature: "tutor_chat",
      }),
    ).resolves.toMatchObject({
      affordable: false,
      reason: "feature_not_entitled",
    });
  });

  it("falls back to unavailable policy when the plan lookup fails", async () => {
    const service = makeService({
      getUserPlan: vi.fn().mockRejectedValue(new Error("plan service down")),
      getAvailable: vi.fn().mockResolvedValue({
        userId: "user-1",
        balance: new PricingDecimal(100),
        reserved: new PricingDecimal(0),
        available: new PricingDecimal(100),
      }),
    });

    await expect(service.canAfford("user-1", new PricingDecimal(25))).resolves.toMatchObject({
      affordable: false,
      reason: "policy_unavailable",
    });
  });

  it("continues when the allowance check fails", async () => {
    const service = makeService({
      getUserPlan: vi.fn().mockResolvedValue({
        userId: "user-1",
        planId: null,
        planKey: null,
        planLabel: null,
        allowance: null,
        entitlements: {},
        creditPolicy: null,
        admission: null,
      }),
      getAvailable: vi.fn().mockResolvedValue({
        userId: "user-1",
        balance: new PricingDecimal(100),
        reserved: new PricingDecimal(0),
        available: new PricingDecimal(100),
      }),
      checkAllowance: vi.fn().mockRejectedValue(new Error("allowance query failed")),
    });

    await expect(service.canAfford("user-1", new PricingDecimal(25))).resolves.toMatchObject({
      affordable: true,
    });
  });

  it("passes allowance checks through to the store", async () => {
    const checkAllowance = vi.fn().mockResolvedValue({
      planId: "pro",
      allowanceRemaining: new PricingDecimal(10),
      periodStart: "2026-07-01",
      periodEnd: "2026-08-01",
    });
    const service = makeService({ checkAllowance });
    await expect(service.checkAllowance("user-1")).resolves.toMatchObject({
      allowanceRemaining: new PricingDecimal(10),
    });
  });

  it("preserves the work error when lease release also fails", async () => {
    const workError = new Error("worker crashed");
    const releaseLease = vi.fn().mockRejectedValue(new Error("release failed"));
    const service = makeService({
      getUserPlan: vi.fn().mockResolvedValue({ planId: null }),
      createLease: vi.fn().mockResolvedValue(leaseResult()),
      releaseLease,
      listQuotaEvents: vi.fn().mockResolvedValue([]),
    });

    await expect(
      service.runBilled("user-1", {
        estimate: new PricingDecimal(10),
        operationKey: "job:release-failure",
        doWork: vi.fn().mockRejectedValue(workError),
      }),
    ).rejects.toBe(workError);
    expect(releaseLease).toHaveBeenCalledOnce();
  });

  it("resumes durable work without another reservation and reuses its settlement key", async () => {
    const settleLease = vi.fn().mockResolvedValue(deductionResult());
    const createLease = vi.fn().mockResolvedValue(leaseResult());
    const credits = makeService({
      getUserPlan: vi.fn().mockResolvedValue({ planId: null }),
      createLease,
      settleLease,
    });
    const options = { operationKey: "job:42", feature: "chat", metadata: { batch: "one" } };
    const original = await credits.beginBilledOperation("user-1", { ...options, estimate: "10" });
    const resumed = credits.resumeBilledOperation(original.userId, original.leaseId, options);
    await original.settle("8");
    await resumed.settle("8");
    expect(createLease).toHaveBeenCalledOnce();
    expect(settleLease).toHaveBeenCalledTimes(2);
    expect(settleLease.mock.calls[1]).toEqual(settleLease.mock.calls[0]);
    expect(settleLease.mock.calls[1]?.[3]).toMatchObject({
      idempotencyKey: "job:42:settle",
      feature: "chat",
      metadata: { batch: "one" },
    });
    expect(() => credits.resumeBilledOperation(" ", original.leaseId, options)).toThrow(/userId/);
    expect(() => credits.resumeBilledOperation("user-1", "", options)).toThrow(/leaseId/);
    expect(() =>
      credits.resumeBilledOperation("user-1", original.leaseId, { operationKey: "" }),
    ).toThrow(/operationKey/);
  });

  it("validates settlement retries before reserving or running work", async () => {
    const createLease = vi.fn();
    const doWork = vi.fn();
    const credits = makeService({ createLease });
    await expect(
      credits.runBilled("user-1", {
        operationKey: "job:invalid",
        estimate: "1",
        doWork,
        settlementAttempts: 0,
      }),
    ).rejects.toThrow(/settlementAttempts/);
    expect(createLease).not.toHaveBeenCalled();
    expect(doWork).not.toHaveBeenCalled();
  });

  it("settles after successful work", async () => {
    const settleLease = vi.fn().mockResolvedValue(deductionResult());
    const service = makeService({
      getUserPlan: vi.fn().mockResolvedValue({
        userId: "user-1",
        planId: null,
        planKey: null,
        planLabel: null,
        allowance: null,
        entitlements: {},
        creditPolicy: null,
        admission: null,
      }),
      createLease: vi.fn().mockResolvedValue(leaseResult()),
      settleLease,
      releaseLease: vi.fn(),
      listQuotaEvents: vi.fn().mockResolvedValue([]),
    });

    const outcome = await service.runBilled("user-1", {
      estimate: new PricingDecimal(10),
      operationKey: "job:45",
      settlementAttempts: 2,
      doWork: vi.fn().mockResolvedValue({ result: "done", actual: new PricingDecimal(8) }),
    });

    expect(outcome.result).toBe("done");
    expect(settleLease).toHaveBeenCalledWith(
      "user-1",
      "lease-1",
      new PricingDecimal(8),
      expect.objectContaining({ idempotencyKey: "job:45:settle" }),
    );
  });

  it("does not release a lease when settlement fails after work succeeds", async () => {
    const releaseLease = vi.fn().mockResolvedValue({ released: true, reason: "aborted" });
    const service = makeService({
      getUserPlan: vi.fn().mockResolvedValue({
        userId: "user-1",
        planId: null,
        planKey: null,
        planLabel: null,
        allowance: null,
        entitlements: {},
        creditPolicy: null,
        admission: null,
      }),
      createLease: vi.fn().mockResolvedValue(leaseResult()),
      settleLease: vi.fn().mockResolvedValue({ error: "expired_lease" }),
      releaseLease,
      listQuotaEvents: vi.fn().mockResolvedValue([]),
    });

    await expect(
      service.runBilled("user-1", {
        estimate: new Decimal(10),
        operationKey: "job:settle-failure",
        doWork: vi.fn().mockResolvedValue({ result: "done", actual: new Decimal(8) }),
      }),
    ).rejects.toThrow(LeaseExpiredError);

    // A settlement can have an unknown commit outcome; replaying the stable
    // settlement key is safe, while releasing here could discard a committed hold.
    expect(releaseLease).not.toHaveBeenCalled();
  });
});

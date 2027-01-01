import Decimal from "decimal.js";
import { describe, expect, it, vi } from "vitest";
import {
  capacityEntitlement,
  fixedJobEntitlement,
  previewMeteredEntitlements,
} from "../src/credits/metered-entitlements.js";

const descriptors = {
  fixed: {
    feature: "read",
    operation: "import",
    metrics: { measures: { jobs: 1 } },
  },
  stream: { feature: "chat", operation: "completion" },
} as const;

function fixture() {
  const plan = {
    entitlements: { read: { value: true }, chat: { value: true } },
    operationAccess: "all",
    allowedOperations: [],
  };
  const getUserPlan = vi.fn().mockResolvedValue(plan);
  const getQuotaState = vi.fn().mockResolvedValue([]);
  const canAfford = vi.fn().mockImplementation(async (_user, amount, options) => {
    const cost = amount?.operation === "import" ? new Decimal(50) : null;
    return {
      affordable: false,
      spendable: new Decimal(60),
      cost,
      reason: options?.feature === "chat" ? "insufficient_credits" : "quota_exceeded",
    };
  });
  const canAffordMany = vi.fn(async (user, requests) =>
    Promise.all(
      requests.map((request: { estimate: unknown; feature?: unknown; operationType?: unknown }) =>
        canAfford(user, request.estimate, request),
      ),
    ),
  );
  const credits = { getUserPlan, getQuotaState, canAffordMany };
  return { credits, plan, getUserPlan, getQuotaState, canAfford };
}

describe("previewMeteredEntitlements", () => {
  it("preserves concurrency denials and unknown costs", async () => {
    const f = fixture();
    f.canAfford.mockResolvedValue({
      affordable: false,
      reason: "concurrency_limit",
      spendable: new Decimal(3),
      cost: null,
    });
    const result = await previewMeteredEntitlements(f.credits, "user", {
      chat: { operation: "completion" },
    });
    expect(result.features.chat).toMatchObject({
      allowed: false,
      reason: "concurrency_limit",
      cost: null,
    });
  });

  it("selects the blocking quota with the fewest remaining uses", async () => {
    const f = fixture();
    f.canAfford.mockResolvedValue({
      affordable: true,
      reason: null,
      spendable: new Decimal(5),
      cost: new Decimal(1),
    });
    f.getQuotaState.mockResolvedValue([
      {
        quotaKey: "jobs",
        operation: "import",
        measure: "jobs",
        enforcement: "block",
        limit: new Decimal(10),
        remaining: new Decimal(4),
        windowEnd: "later",
      },
      {
        quotaKey: "bytes",
        operation: "import",
        measure: "bytes",
        enforcement: "block",
        limit: new Decimal(20),
        remaining: new Decimal(6),
        windowEnd: "sooner",
      },
    ]);
    const result = await previewMeteredEntitlements(f.credits, "user", {
      import: { operation: "import", metrics: { measures: { jobs: 1, bytes: 3 } } },
    });
    expect(result.features.import).toMatchObject({
      remaining: new Decimal(6),
      quotaUnits: new Decimal(3),
      resetsAt: "sooner",
    });
  });

  it("quotes configurable operations and applies blocking quota and deferred affordability", async () => {
    const f = fixture();
    f.getQuotaState.mockResolvedValue([
      {
        quotaKey: "imports",
        operation: "import",
        measure: "jobs",
        enforcement: "block",
        limit: new Decimal(5),
        remaining: new Decimal(0),
        windowEnd: "tomorrow",
      },
    ]);
    const result = await previewMeteredEntitlements(f.credits, "user", descriptors);
    expect(result.available.toString()).toBe("60");
    expect(result.features.fixed).toMatchObject({
      allowed: false,
      reason: "quota_exceeded",
      resetsAt: "tomorrow",
      cost: new Decimal(50),
    });
    expect(result.features.stream).toMatchObject({
      allowed: false,
      reason: "insufficient_credits",
      cost: null,
    });
    expect(f.canAfford).toHaveBeenCalledWith(
      "user",
      { operation: "import", measures: { jobs: 1 } },
      {
        estimate: { operation: "import", measures: { jobs: 1 } },
        operationType: "import",
        feature: "read",
      },
    );
    expect(f.canAfford).toHaveBeenCalledWith("user", null, {
      estimate: null,
      operationType: "completion",
      feature: "chat",
    });
  });

  it("reports excluded operations from the preview", async () => {
    const f = fixture();
    f.getUserPlan.mockResolvedValue({
      ...f.plan,
      operationAccess: "listed",
      allowedOperations: ["completion"],
    });
    f.canAfford.mockImplementation(async (_user, _amount, options) => ({
      affordable: false,
      spendable: new Decimal(60),
      cost: null,
      reason: options?.feature === "read" ? "operation_not_allowed" : "insufficient_credits",
    }));
    const result = await previewMeteredEntitlements(f.credits, "user", descriptors);
    expect(result.features.fixed.reason).toBe("not_entitled");
    expect(result.features.stream.reason).toBe("insufficient_credits");
    expect(f.canAfford).toHaveBeenCalledTimes(2);
  });

  it("ignores soft quotas, respects entitlement changes, and clamps negative display funds", async () => {
    const f = fixture();
    f.getQuotaState.mockResolvedValue([
      {
        quotaKey: "imports",
        operation: "import",
        measure: "jobs",
        enforcement: "allow",
        limit: new Decimal(5),
        remaining: new Decimal(0),
        windowEnd: "tomorrow",
      },
    ]);
    f.canAfford.mockImplementation(async (_user, _amount, options) => ({
      affordable: true,
      spendable: new Decimal(-1),
      cost: new Decimal(0),
      reason: options?.feature === "read" ? "feature_not_entitled" : null,
    }));
    const result = await previewMeteredEntitlements(f.credits, "user", descriptors);
    expect(result.available.toString()).toBe("-1");
    expect(result.features.fixed).toMatchObject({
      reason: "not_entitled",
      limit: null,
      remaining: null,
    });
    expect(result.features.stream.allowed).toBe(true);
  });

  it("fails closed if any affordability check reports an unavailable policy", async () => {
    const f = fixture();
    f.canAfford.mockResolvedValue({
      affordable: false,
      spendable: new Decimal(0),
      cost: new Decimal(0),
      reason: "policy_unavailable",
    });
    await expect(previewMeteredEntitlements(f.credits, "user", descriptors)).rejects.toThrow(
      "Invalid entitlement descriptor 'fixed'",
    );
  });
});

describe("meteredEntitlementReasonAt", () => {
  it("allocates decimal quota units and credits, with quota taking precedence", async () => {
    const { meteredEntitlementReasonAt } = await import("../src/credits/metered-entitlements.js");
    const entitlement = {
      allowed: true,
      reason: null,
      limit: new Decimal(5),
      remaining: new Decimal(3),
      resetsAt: null,
      cost: new Decimal("0.1"),
      quotaUnits: new Decimal("1.5"),
    };
    expect(meteredEntitlementReasonAt(entitlement, "0.3", 1)).toBeNull();
    expect(meteredEntitlementReasonAt(entitlement, "0.19", 1)).toBe("insufficient_credits");
    expect(meteredEntitlementReasonAt(entitlement, "0", 2)).toBe("quota_exceeded");
    expect(
      meteredEntitlementReasonAt(
        { ...entitlement, remaining: null, cost: new Decimal(0) },
        "0",
        50,
      ),
    ).toBeNull();
    expect(
      meteredEntitlementReasonAt(
        { ...entitlement, reason: "not_entitled", allowed: false },
        "100",
        0,
      ),
    ).toBe("not_entitled");
    expect(() => meteredEntitlementReasonAt(entitlement, "1", -1)).toThrow(RangeError);
  });
});

describe("fixed job and capacity entitlements", () => {
  it("builds the standard quota and metrics while allowing a distinct operation", () => {
    expect(fixedJobEntitlement("import", "read")).toEqual({
      feature: "read",
      operation: "import",
      metrics: {},
    });
    expect(fixedJobEntitlement("read").operation).toBe("read");
  });

  it("clamps exhausted capacity and denies missing or malformed limits", () => {
    expect(capacityEntitlement(5, 2)).toEqual({ allowed: true, limit: 5, remaining: 3 });
    expect(capacityEntitlement(1, 4)).toEqual({ allowed: false, limit: 1, remaining: 0 });
    for (const value of [undefined, null, "5", -1, 1.5, Infinity, NaN]) {
      expect(capacityEntitlement(value, 0)).toEqual({ allowed: false, limit: 0, remaining: 0 });
    }
    for (const count of [-1, 1.5, Infinity, NaN]) {
      expect(() => capacityEntitlement(5, count)).toThrow(RangeError);
    }
  });
});

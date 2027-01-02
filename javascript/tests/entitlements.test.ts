import { describe, expect, it, vi } from "vitest";
import { z } from "zod";
import { loadConfigFromDict, canonicalBursarConfigDict } from "../src/config.js";
import { generateEntitlements } from "../src/generate-entitlements.js";
import { createEntitlementsHandler } from "../src/nextjs.js";
import { PricingEngine } from "../src/engine.js";

const catalog = {
  version: 1,
  catalog: { default_plan: "pro" },
  plans: { pro: { display_name: "Pro", allowed_operations: "all" } },
  pricing: {
    operations: {
      write: { charge: 5, expose: "publish" },
      private_cost: { charge: 2 },
      messages: { measures: { tokens: "token" }, charge: "tokens * 2", expose: true },
    },
  },
  entitlements: {
    features: {
      mobile: { type: "boolean", default: false, expose: true },
      slots: { type: "integer", default: 1, expose: { as: "books", kind: "capacity" } },
    },
  },
};

describe("public entitlement discovery", () => {
  it("keeps public names through canonicalization and omits private accounting", () => {
    const canonical = canonicalBursarConfigDict(catalog);
    const config = loadConfigFromDict(canonical);
    const generated = generateEntitlements(config);
    expect(generated).toBe(generateEntitlements(loadConfigFromDict(catalog)));
    expect(generated).toContain("publish: operationAccess");
    expect(generated).toContain("books: capacityAccess");
    expect(generated).toContain('CapacityCounterKey = "slots"');
    expect(generated).not.toContain("private_cost");
    expect(new PricingEngine(config).entitlementDescriptors("pro")).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ name: "publish", metrics: { measures: { jobs: "1" } } }),
        expect.objectContaining({ name: "messages", metrics: undefined }),
      ]),
    );
  });

  it.each([
    [-1, 0],
    [0, -1],
  ])("rejects negative exposed capacities (%i, %i)", (initial, override) => {
    const { slots } = catalog.entitlements.features;
    expect(() =>
      loadConfigFromDict({
        ...catalog,
        entitlements: { features: { slots: { ...slots, default: initial } } },
        plans: { pro: { ...catalog.plans.pro, features: { slots: override } } },
      }),
    ).toThrow(/capacity.*nonnegative/);
  });

  it("rejects conflicting aliases", () => {
    const collision = structuredClone(catalog);
    collision.pricing.operations.write.expose = "mobile";
    expect(() => loadConfigFromDict(collision)).toThrow(/duplicate public entitlement/);
  });

  it.each([true, 0, "slots"])("rejects ambiguous integer exposure %s", (expose) => {
    expect(() =>
      loadConfigFromDict({
        version: 1,
        entitlements: { features: { slots: { type: "integer", default: 1, expose } } },
      }),
    ).toThrow();
  });
});

describe("entitlements handler", () => {
  const request = new Request("https://example.test/api/entitlements?userId=other");
  it("does not initialize billing for unauthenticated callers", async () => {
    const bursar = vi.fn();
    const response = await createEntitlementsHandler({ bursar, resolveUserId: () => null })(
      request,
    );
    expect(response.status).toBe(401);
    expect(response.headers.get("Cache-Control")).toBe("private, no-store");
    expect(bursar).not.toHaveBeenCalled();
  });

  it("uses only the session identity, preserves decimal strings and never caches", async () => {
    const data = { plan: "pro", credits: { available: "9007199254740993.12" }, features: {} };
    const snapshot = vi.fn().mockResolvedValue(data);
    const handler = createEntitlementsHandler({
      bursar: async () => ({ entitlements: { snapshot } }),
      resolveUserId: () => "alice",
      exposureCatalog: "active",
    });
    const response = await handler(request);
    expect(snapshot).toHaveBeenCalledWith("alice", {
      counters: undefined,
      exposureCatalog: "active",
    });
    expect(response.headers.get("Cache-Control")).toBe("private, no-store");
    expect(await response.json()).toEqual(data);
  });

  it("returns the parsed snapshot and strips keys outside the contract", async () => {
    const schema = z.object({
      plan: z.string(),
      credits: z.object({ available: z.string() }),
      features: z.object({ publish: z.object({ allowed: z.boolean() }) }),
    });
    const snapshot = vi.fn().mockResolvedValue({
      plan: "pro",
      credits: { available: "4" },
      features: { publish: { allowed: true, internal: "hidden" }, old_alias: { allowed: true } },
      private: "hidden",
    });
    const handler = createEntitlementsHandler({
      bursar: { entitlements: { snapshot } },
      resolveUserId: () => "alice",
      exposureCatalog: "active",
      schema,
    });
    const response = await handler(request);
    expect(await response.json()).toEqual({
      plan: "pro",
      credits: { available: "4" },
      features: { publish: { allowed: true } },
    });
  });

  it("propagates contract mismatches to the host", async () => {
    const schema = z.object({
      features: z.object({ publish: z.object({ allowed: z.boolean() }) }),
    });
    const snapshot = vi.fn().mockResolvedValue({ features: { old_alias: { allowed: true } } });
    const handler = createEntitlementsHandler({
      bursar: { entitlements: { snapshot } },
      resolveUserId: () => "alice",
      schema,
    });
    await expect(handler(request)).rejects.toBeInstanceOf(z.ZodError);
  });
});

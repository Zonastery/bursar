import { describe, expect, it, vi } from "vitest";
import { z } from "zod";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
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

  it("generates an executable schema for projected snapshots", () => {
    const directory = mkdtempSync(join(process.cwd(), ".entitlements-test-"));
    try {
      writeFileSync(
        join(directory, "entitlements.ts"),
        generateEntitlements(loadConfigFromDict(catalog)),
      );
      writeFileSync(
        join(directory, "check.ts"),
        `
        import { entitlementsSnapshotSchema as schema } from "./entitlements.ts";
        const operation = { allowed: true, reason: null, limit: "4", remaining: "3", resetsAt: "2026-01-01T00:00:00Z", cost: "1" };
        const snapshot = { plan: "pro", credits: { available: "10.25" }, features: {
          publish: operation, messages: operation, mobile: { allowed: true, reason: null },
          books: { allowed: true, reason: null, current: 1, limit: 2, remaining: 1, resetsAt: null },
        } };
        if (!schema.safeParse(snapshot).success) throw Error("valid snapshot rejected");
        if (schema.safeParse({ ...snapshot, credits: { available: 10.25 } }).success) throw Error("numeric credit accepted");
        if (schema.safeParse({ ...snapshot, features: { ...snapshot.features, books: { ...snapshot.features.books, current: -1 } } }).success) throw Error("negative count accepted");
        if (schema.safeParse({ ...snapshot, features: { ...snapshot.features, books: { ...snapshot.features.books, remaining: 2 } } }).success) throw Error("invalid capacity accepted");
        if (schema.safeParse({ ...snapshot, features: { ...snapshot.features, mobile: { allowed: true, reason: "not_entitled" } } }).success) throw Error("invalid boolean reason accepted");
        if (schema.safeParse({ ...snapshot, features: { ...snapshot.features, publish: { ...operation, resetsAt: "later" } } }).success) throw Error("invalid reset accepted");
        if (schema.safeParse({ ...snapshot, plan: "" }).success) throw Error("empty plan accepted");
        if (schema.safeParse({ ...snapshot, credits: { available: "-1" } }).success) throw Error("negative credits accepted");
      `,
      );
      const result = spawnSync(process.execPath, [join(directory, "check.ts")], {
        encoding: "utf8",
      });
      expect(result.stderr).toBe("");
      expect(result.status).toBe(0);
    } finally {
      rmSync(directory, { recursive: true, force: true });
    }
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
    });
    const response = await handler(request);
    expect(snapshot).toHaveBeenCalledWith("alice", {
      counters: undefined,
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

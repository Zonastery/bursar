import { describe, expect, it, vi } from "vitest";
import { LeaseNotFoundError, StaleQuoteError } from "../src/errors.js";
import { CatalogRuntime } from "../src/credits/catalog-runtime.js";
import { PricingEngine } from "../src/engine.js";
import type { CreditStore } from "../src/credits/store.js";
import { noopLogger } from "../src/shared/logger.js";
import type { BursarConfigData } from "../src/config.js";

const CONFIG = {
  version: 1,
  catalog: { default_plan: "captured_plan" },
  pricing: {
    operations: {
      completion: {
        measures: { tokens: { unit: "token" } },
        dimensions: {},
      },
    },
    rate_cards: {
      captured: {
        operations: {
          completion: {
            rules: [],
            unmatched: {
              action: "charge",
              charge: { type: "expression", formula: "tokens * 2" },
            },
          },
        },
      },
      current: {
        operations: {
          completion: {
            rules: [],
            unmatched: {
              action: "charge",
              charge: { type: "expression", formula: "tokens * 10" },
            },
          },
        },
      },
    },
  },
  credits: {
    buckets: { default: { priority: 1, expiry: { type: "never" } } },
    default_bucket: "default",
  },
  plans: {
    captured_plan: {
      display_name: "Captured",
      rank: 1,
      rate_card: "captured",
      allowed_operations: ["completion"],
    },
  },
} satisfies BursarConfigData;

function testStore(value: Partial<CreditStore>): CreditStore {
  // SAFETY: Each fixture implements the CreditStore methods exercised by its scenario.
  return value as CreditStore;
}

describe("CatalogRuntime lease pricing", () => {
  it("waits for invalidated active pricing when there is no plan", async () => {
    const singleCardConfig = {
      ...CONFIG,
      pricing: { ...CONFIG.pricing, rate_cards: { captured: CONFIG.pricing.rate_cards.captured } },
    };
    const response = Promise.withResolvers<{
      id: string;
      version: number;
      config: typeof singleCardConfig;
    }>();
    const runtime = new CatalogRuntime(
      testStore({ getActiveCatalog: vi.fn(() => response.promise) }),
      PricingEngine.fromDict(singleCardConfig),
      noopLogger,
      0,
    );
    runtime.invalidate();
    let settled = false;
    const quote = runtime
      .costOf({ operation: "completion", measures: { tokens: 1 } })
      .then((value) => {
        settled = true;
        return value;
      });
    await Promise.resolve();
    expect(settled).toBe(false);
    response.resolve({ id: "revision-2", version: 2, config: singleCardConfig });
    await expect(quote).resolves.toMatchObject({ catalogVersion: 2 });
    expect(runtime.pricingVersion(runtime.currentEngine!)).toBe(2);
  });

  it("refreshes explicitly invalidated catalogs even when automatic refresh is disabled", async () => {
    const getActiveCatalog = vi
      .fn()
      .mockResolvedValue({ id: "revision-2", version: 2, config: CONFIG });
    const runtime = new CatalogRuntime(
      testStore({ getActiveCatalog }),
      PricingEngine.fromDict(CONFIG),
      noopLogger,
      0,
    );
    await runtime.refreshIfStale();
    expect(getActiveCatalog).not.toHaveBeenCalled();
    runtime.invalidate();
    expect(runtime.currentEngine).toBeNull();
    await runtime.refreshIfStale();
    expect(getActiveCatalog).toHaveBeenCalledOnce();
    expect(runtime.pricingVersion(runtime.currentEngine!)).toBe(2);
  });

  it("prevents a refresh started before invalidation from installing stale pricing", async () => {
    const oldRead = Promise.withResolvers<{
      id: string;
      version: number;
      config: typeof CONFIG;
    }>();
    const getActiveCatalog = vi
      .fn()
      .mockReturnValueOnce(oldRead.promise)
      .mockResolvedValueOnce({ id: "revision-2", version: 2, config: CONFIG });
    const runtime = new CatalogRuntime(testStore({ getActiveCatalog }), null, noopLogger, 0);
    runtime.invalidate();
    const oldRefresh = runtime.refreshIfStale();
    const oldOutcome = oldRefresh.catch((error: unknown) => error);
    runtime.invalidate();
    await runtime.refreshIfStale();
    oldRead.resolve({ id: "revision-1", version: 1, config: CONFIG });
    expect(await oldOutcome).toBeInstanceOf(Error);
    expect(runtime.pricingVersion(runtime.currentEngine!)).toBe(2);
  });

  it("retries a confirmed stale quote only once, even with cache TTL zero", async () => {
    const runtime = new CatalogRuntime(
      testStore({}),
      PricingEngine.fromDict(CONFIG),
      noopLogger,
      0,
    );
    const reload = vi.spyOn(runtime, "loadFromStore").mockResolvedValue();
    const action = vi.fn().mockRejectedValue(new StaleQuoteError("stale"));
    await expect(runtime.withFreshQuote(action)).rejects.toBeInstanceOf(StaleQuoteError);
    expect(action).toHaveBeenCalledTimes(2);
    expect(reload).toHaveBeenCalledOnce();
  });

  it("invalidates the active engine only after publication succeeds", async () => {
    const original = PricingEngine.fromDict(CONFIG);
    const publishAndActivateCatalog = vi.fn().mockResolvedValue("revision-2");
    const store = testStore({
      publishAndActivateCatalog,
      getActiveCatalog: vi.fn().mockResolvedValue({ id: "revision-2", version: 2, config: CONFIG }),
    });
    const runtime = new CatalogRuntime(store, original, noopLogger, 0);

    await expect(runtime.publishAndActivate(CONFIG, "release-2")).resolves.toBe("revision-2");

    expect(runtime.currentEngine).toBeNull();
    expect(store.getActiveCatalog).not.toHaveBeenCalled();
    await runtime.refreshIfStale();
    expect(runtime.pricingVersion(runtime.currentEngine!)).toBe(2);
    expect(publishAndActivateCatalog).toHaveBeenCalledOnce();
  });

  it("keeps the committed catalog when publication fails", async () => {
    const original = PricingEngine.fromDict(CONFIG);
    const store = testStore({
      publishAndActivateCatalog: vi.fn().mockRejectedValue(new Error("write failed")),
    });
    const runtime = new CatalogRuntime(store, original, noopLogger, 0);

    await expect(runtime.publishAndActivate(CONFIG)).rejects.toThrow("write failed");

    expect(runtime.currentEngine).toBe(original);
  });

  it.each(["publish", "activate"] as const)(
    "returns the committed %s result even if subsequent active pricing fails",
    async (action) => {
      const getActiveCatalog = vi
        .fn()
        .mockRejectedValueOnce(new Error("read failed"))
        .mockResolvedValueOnce({ id: "revision-2", version: 2, config: CONFIG });
      const runtime = new CatalogRuntime(
        testStore({
          publishAndActivateCatalog: vi.fn().mockResolvedValue("revision-2"),
          activateCatalogRevision: vi.fn().mockResolvedValue("revision-2"),
          getActiveCatalog,
        }),
        PricingEngine.fromDict(CONFIG),
        noopLogger,
        0,
      );
      await expect(
        action === "publish" ? runtime.publishAndActivate(CONFIG) : runtime.activateRevision(2),
      ).resolves.toBe("revision-2");
      expect(runtime.currentEngine).toBeNull();
      expect(getActiveCatalog).not.toHaveBeenCalled();
      await expect(
        runtime.costOf({ operation: "completion", measures: { tokens: 1 } }),
      ).rejects.toThrow("read failed");
      expect(runtime.currentEngine).toBeNull();
      await runtime.refreshIfStale();
      expect(runtime.pricingVersion(runtime.currentEngine!)).toBe(2);
    },
  );

  it("does not install an in-flight refresh after a successful activation", async () => {
    const oldRead = Promise.withResolvers<{
      id: string;
      version: number;
      config: typeof CONFIG;
    }>();
    const getActiveCatalog = vi
      .fn()
      .mockImplementationOnce(() => oldRead.promise)
      .mockResolvedValueOnce({ id: "revision-2", version: 2, config: CONFIG });
    const runtime = new CatalogRuntime(
      testStore({
        getActiveCatalog,
        activateCatalogRevision: vi.fn().mockResolvedValue("revision-2"),
      }),
      PricingEngine.fromDict(CONFIG),
      noopLogger,
      1,
    );
    await new Promise((resolve) => setTimeout(resolve, 5));
    const refresh = runtime.refreshIfStale();
    await Promise.resolve();
    await runtime.activateRevision(2);
    expect(runtime.currentEngine).toBeNull();
    oldRead.resolve({ id: "revision-1", version: 1, config: CONFIG });
    await expect(refresh).rejects.toThrow();
    expect(runtime.currentEngine).toBeNull();
    await runtime.refreshIfStale();
    expect(runtime.pricingVersion(runtime.currentEngine!)).toBe(2);
  });

  it.each(["load", "publish", "activate"] as const)(
    "does not let an older explicit load replace a later %s at TTL zero",
    async (laterAction) => {
      const oldRead = Promise.withResolvers<{
        id: string;
        version: number;
        config: typeof CONFIG;
      }>();
      const getActiveCatalog = vi
        .fn()
        .mockImplementationOnce(() => oldRead.promise)
        .mockResolvedValueOnce({
          id: "revision-2",
          version: 2,
          config: CONFIG,
        });
      const runtime = new CatalogRuntime(
        testStore({
          getActiveCatalog,
          publishAndActivateCatalog: vi.fn().mockResolvedValue("revision-2"),
          activateCatalogRevision: vi.fn().mockResolvedValue("revision-2"),
        }),
        PricingEngine.fromDict(CONFIG),
        noopLogger,
        0,
      );
      const oldLoad = runtime.loadFromStore();
      if (laterAction === "load") await runtime.loadFromStore();
      else if (laterAction === "publish") await runtime.publishAndActivate(CONFIG);
      else await runtime.activateRevision(2);
      await runtime.refreshIfStale();
      const current = runtime.currentEngine;
      expect(current).not.toBeNull();
      expect(runtime.pricingVersion(current!)).toBe(2);
      oldRead.resolve({ id: "revision-1", version: 1, config: CONFIG });
      await expect(oldLoad).rejects.toThrow(/Catalog changed while loading/);
      expect(runtime.currentEngine).toBe(current);
    },
  );

  it.each(["publish", "activate"] as const)(
    "loads a cold catalog for the first active quote after %s with expiry disabled",
    async (action) => {
      const config = {
        ...CONFIG,
        pricing: {
          ...CONFIG.pricing,
          rate_cards: { captured: CONFIG.pricing.rate_cards.captured },
        },
      };
      const getActiveCatalog = vi.fn().mockResolvedValue({ id: "revision-3", version: 3, config });
      const runtime = new CatalogRuntime(
        testStore({
          getActiveCatalog,
          publishAndActivateCatalog: vi.fn().mockResolvedValue("revision-3"),
          activateCatalogRevision: vi.fn().mockResolvedValue("revision-3"),
        }),
        null,
        noopLogger,
        0,
      );
      if (action === "publish") await runtime.publishAndActivate(config);
      else await runtime.activateRevision(3);
      expect(getActiveCatalog).not.toHaveBeenCalled();
      const metrics = { operation: "completion", measures: { tokens: 1 } };
      const quotes = await Promise.all([runtime.costOf(metrics), runtime.costOf(metrics)]);
      expect(quotes.map((quote) => quote.catalogVersion)).toEqual([3, 3]);
      expect(getActiveCatalog).toHaveBeenCalledOnce();
    },
  );

  it("blocks stale callers until the shared catalog refresh completes", async () => {
    const response = Promise.withResolvers<{
      id: string;
      version: number;
      config: typeof CONFIG;
    }>();
    const getActiveCatalog = vi.fn(() => response.promise);
    const store = testStore({ getActiveCatalog });
    const runtime = new CatalogRuntime(store, PricingEngine.fromDict(CONFIG), noopLogger, 1);
    await new Promise((resolve) => setTimeout(resolve, 5));

    let settled = false;
    const first = runtime.refreshIfStale().then(() => {
      settled = true;
    });
    const second = runtime.refreshIfStale();
    await Promise.resolve();

    expect(settled).toBe(false);
    expect(getActiveCatalog).toHaveBeenCalledOnce();
    response.resolve({ id: "revision-2", version: 2, config: CONFIG });
    await Promise.all([first, second]);
  });

  it("shares the active engine and coalesces concurrent reads of each immutable revision", async () => {
    const getCatalogRevision = vi.fn().mockResolvedValue({ id: "v1", version: 1, config: CONFIG });
    const runtime = new CatalogRuntime(
      testStore({
        getCatalogRevision,
        getActiveCatalog: vi.fn().mockResolvedValue({ id: "v2", version: 2, config: CONFIG }),
        getUserPlan: vi
          .fn()
          .mockResolvedValueOnce({ catalogVersion: 2, rateCard: "captured" })
          .mockResolvedValue({ catalogVersion: 1, rateCard: "captured" }),
      }),
      null,
      noopLogger,
      0,
    );
    await runtime.loadFromStore();
    const metrics = { operation: "completion", measures: { tokens: 3 } };
    const active = await runtime.costOf(metrics, "active-user");
    expect(active.catalogVersion).toBe(2);
    expect(getCatalogRevision).not.toHaveBeenCalled();
    const pinned = await Promise.all([
      runtime.costOf(metrics, "pinned-user-1"),
      runtime.costOf(metrics, "pinned-user-2"),
    ]);
    expect(pinned.map((quote) => quote.catalogVersion)).toEqual([1, 1]);
    await runtime.loadFromStore();
    await runtime.costOf(metrics, "pinned-user-3");
    expect(getCatalogRevision).toHaveBeenCalledExactlyOnceWith(1);
  });

  it("uses one plan snapshot for the catalog revision and rate card", async () => {
    const getUserPlan = vi
      .fn()
      .mockResolvedValueOnce({ catalogVersion: 7, rateCard: "captured" })
      .mockResolvedValueOnce({ catalogVersion: 8, rateCard: "current" });
    const getCatalogRevision = vi.fn().mockResolvedValue({ config: CONFIG });
    const runtime = new CatalogRuntime(
      testStore({ getUserPlan, getCatalogRevision }),
      null,
      noopLogger,
      0,
    );

    const result = await runtime.costOf(
      { operation: "completion", measures: { tokens: 3 } },
      "user-1",
    );

    expect(result.amount.toString()).toBe("6");
    expect(getUserPlan).toHaveBeenCalledOnce();
    expect(getCatalogRevision).toHaveBeenCalledWith(7);
  });

  it("uses the catalog and rate card captured at lease admission", async () => {
    const getLeasePricingContext = vi.fn().mockResolvedValue({
      catalogVersion: 7,
      operationType: "completion",
      planId: "plan-id",
      planKey: "captured_plan",
      rateCard: "captured",
    });
    const getCatalogRevision = vi.fn().mockResolvedValue({
      id: "revision-7",
      version: 7,
      config: CONFIG,
    });
    const getUserPlan = vi.fn().mockResolvedValue({ rateCard: "current" });
    const store = testStore({
      getLeasePricingContext,
      getCatalogRevision,
      getUserPlan,
    });
    const runtime = new CatalogRuntime(store, null, noopLogger, 0);

    const result = await runtime.costOf(
      { operation: "completion", measures: { tokens: 3 } },
      "user-1",
      "lease-1",
    );

    expect(result.amount.toString()).toBe("6");
    expect(getLeasePricingContext).toHaveBeenCalledWith("user-1", "lease-1");
    expect(getCatalogRevision).toHaveBeenCalledWith(7);
    expect(getUserPlan).not.toHaveBeenCalled();
  });

  it("rejects settlement metrics for a different operation", async () => {
    const getCatalogRevision = vi.fn();
    const runtime = new CatalogRuntime(
      testStore({
        getLeasePricingContext: vi.fn().mockResolvedValue({ operationType: "completion" }),
        getCatalogRevision,
      }),
      null,
      noopLogger,
      0,
    );
    await expect(runtime.costOf({ operation: "export" }, "user-1", "lease-1")).rejects.toThrow(
      /must match the reserved operation/,
    );
    expect(getCatalogRevision).not.toHaveBeenCalled();
  });

  it("rejects metric settlement when the subject-owned lease is missing", async () => {
    const store = testStore({
      getLeasePricingContext: vi.fn().mockResolvedValue(null),
    });
    const runtime = new CatalogRuntime(store, null, noopLogger, 0);

    await expect(
      runtime.costOf(
        { operation: "completion", measures: { tokens: 1 } },
        "user-1",
        "lease-missing",
      ),
    ).rejects.toBeInstanceOf(LeaseNotFoundError);
  });
});

describe("catalog provider environments", () => {
  it.each(["test", "live"] as const)(
    "preserves all bindings when publishing and drafting from %s",
    async (environment) => {
      const publishAndActivateCatalog = vi.fn().mockResolvedValue("revision");
      const publishCatalogDraft = vi.fn().mockResolvedValue("draft");
      const store = testStore({
        providerEnvironment: environment,
        publishAndActivateCatalog,
        publishCatalogDraft,
        getActiveCatalog: vi.fn().mockResolvedValue({ id: "revision", version: 1, config: CONFIG }),
      });
      const runtime = new CatalogRuntime(store, null, noopLogger, 0);
      const config: BursarConfigData = {
        ...CONFIG,
        commerce: {
          providers: { stripe: { type: "stripe" } },
          offers: {
            monthly: {
              type: "subscription",
              display_name: "Monthly",
              plan: "captured_plan",
              billing_interval: { unit: "month" },
              price: { amount_minor: 100, currency: "USD" },
              providers: {
                stripe: {
                  type: "stripe_price",
                  price_id: { test: "price_test", live: "price_live" },
                },
              },
            },
          },
        },
      };
      const original = structuredClone(config);
      await runtime.publishAndActivate(config);
      await runtime.publishDraft(config);
      for (const call of [
        publishAndActivateCatalog.mock.calls[0],
        publishCatalogDraft.mock.calls[0],
      ]) {
        expect(call?.[0].commerce.offers.monthly.providers.stripe.price_id).toEqual({
          test: "price_test",
          live: "price_live",
        });
      }
      expect(config).toEqual(original);
    },
  );
});

import { describe, expect, it, vi } from "vitest";
import { AccountService, Bursar, type BursarOptions } from "../src/bursar.js";
import type { BillingStore } from "../src/billing/billing-store.js";
import type { BillingEvent } from "../src/billing/types/index.js";
import type { CreditStore } from "../src/credits/store.js";
import { PostgresStore } from "../src/credits/postgres/store.js";
import { PostgresBillingStore } from "../src/billing/postgres/store.js";
import {
  CapabilityNotConfiguredError,
  CommerceNotConfiguredError,
  CatalogNotLoadedError,
} from "../src/index.js";

function testCreditStore(value: Partial<CreditStore>): CreditStore {
  // SAFETY: Each fixture implements the CreditStore methods used by its scenario.
  return value as CreditStore;
}

function testBillingStore(value: Partial<BillingStore>): BillingStore {
  // SAFETY: Each fixture implements the BillingStore methods used by its scenario.
  return value as BillingStore;
}

describe("Bursar facade", () => {
  it("passes the complete signup event to one store operation", async () => {
    const result = { accountId: "user-1", planKey: "free", planAssigned: true, grants: [] };
    const provisionAccount = vi.fn<CreditStore["provisionAccount"]>().mockResolvedValue(result);
    const accounts = new AccountService({ provisionAccount });
    const event = { accountId: "user-1", eventKey: "signup:user-1", region: "IN" };
    await expect(accounts.onAccountCreated(event)).resolves.toEqual(result);
    expect(provisionAccount).toHaveBeenCalledExactlyOnceWith(event);
  });

  it("validates signup identity before writing to the store", async () => {
    const provisionAccount = vi.fn<CreditStore["provisionAccount"]>();
    const accounts = new AccountService({ provisionAccount });

    await expect(
      accounts.onAccountCreated({ accountId: " ", eventKey: "signup:1" }),
    ).rejects.toThrow(/accountId/);
    await expect(accounts.onAccountCreated({ accountId: "user-1", eventKey: "" })).rejects.toThrow(
      /eventKey/,
    );
    expect(provisionAccount).not.toHaveBeenCalled();
  });

  it("owns one credit service and exposes catalog operations", async () => {
    const active = { version: 3 };
    const getActiveCatalog = vi.fn().mockResolvedValue(active);
    const getCatalogHistory = vi.fn().mockResolvedValue([active]);
    const getCatalogRevision = vi.fn().mockResolvedValue(active);
    const applyDuePlanChanges = vi.fn().mockResolvedValue(2);
    const creditStore = testCreditStore({
      getActiveCatalog,
      getCatalogHistory,
      getCatalogRevision,
      applyDuePlanChanges,
    });
    const bursar = new Bursar({ creditStore });

    expect(bursar.billing).toBeNull();
    expect(bursar.catalog).toBeDefined();
    await expect(bursar.catalog.getActive()).resolves.toBe(active);
    await expect(bursar.catalog.getHistory()).resolves.toEqual([active]);
    await expect(bursar.catalog.getRevision(3)).resolves.toBe(active);
    expect(getCatalogRevision).toHaveBeenCalledExactlyOnceWith(3);
    await expect(bursar.catalog.applyDueChanges(25)).resolves.toBe(2);
    expect(applyDuePlanChanges).toHaveBeenCalledWith(25);
  });

  it("scopes facade storefront offers while leaving config available for full inspection", async () => {
    const config = {
      version: 1,
      credits: {},
      catalog: { default_plan: "free" },
      plans: { free: { display_name: "Free" } },
      commerce: {
        providers: { dodo: { type: "dodo" }, stripe: { type: "stripe" } },
        offers: {
          test_offer: {
            type: "subscription",
            display_name: "Test",
            plan: "free",
            billing_interval: { unit: "month" },
            price: { amount_minor: 100, currency: "USD" },
            providers: { dodo: { product_id: { test: "test_id" } } },
          },
          live_offer: {
            type: "subscription",
            display_name: "Live",
            availability: {
              starts_at: "2025-01-01T00:00:00Z",
              ends_at: "2025-02-01T00:00:00Z",
              regions: ["IN"],
            },
            plan: "free",
            billing_interval: { unit: "month" },
            price: { amount_minor: 200, currency: "USD" },
            providers: { dodo: { product_id: { live: "live_id" } } },
          },
          other_offer: {
            type: "subscription",
            display_name: "Other",
            plan: "free",
            billing_interval: { unit: "month" },
            price: { amount_minor: 300, currency: "USD" },
            providers: { stripe: { price_id: { live: "other_id" } } },
          },
        },
      },
    };
    const creditStore = testCreditStore({
      providerEnvironment: "live",
      getActiveCatalog: vi.fn().mockResolvedValue({ config }),
    });
    const billingStore = testBillingStore({ providerEnvironment: "live" });
    const bursar = new Bursar({
      creditStore,
      billingStore,
      commerceOptions: {
        providerEnvironment: "live",
        providers: {
          dodo: () => {
            throw new Error("projection must not construct provider");
          },
        },
      },
    });
    expect(
      (
        await bursar.catalog.publicView({ region: "IN", at: new Date("2025-01-01T00:00:00Z") })
      ).plans[0]?.offers.map((offer) => offer.key),
    ).toEqual(["live_offer"]);
    const marketing = new Bursar({ creditStore });
    expect(
      (
        await marketing.catalog.publicView({ region: "IN", at: new Date("2025-01-01T00:00:00Z") })
      ).plans[0]?.offers.map((offer) => offer.key),
    ).toEqual(["live_offer", "other_offer"]);
    expect(
      (await bursar.catalog.publicView({ region: "IN", at: new Date("2025-02-01T00:00:00Z") }))
        .plans[0]?.offers,
    ).toHaveLength(0);
    expect(
      (await bursar.catalog.publicView({ at: new Date("2025-01-01T00:00:00Z") })).plans[0]?.offers,
    ).toHaveLength(0);
    expect(
      (await bursar.catalog.publicView({ region: "IN", at: new Date("2024-12-31T23:59:59Z") }))
        .plans[0]?.offers,
    ).toHaveLength(0);
    await expect(bursar.catalog.publicView({ at: new Date(NaN) })).rejects.toThrow("valid date");
    expect(Object.keys((await marketing.catalog.getConfig()).commerce.offers)).toHaveLength(3);
  });

  it("rejects billing and commerce options that cannot be applied", () => {
    const creditStore = testCreditStore({});

    // SAFETY: This intentionally invalid option shape exercises Bursar's runtime validation.
    expect(() => new Bursar({ creditStore, billingOptions: {} } as BursarOptions)).toThrow(
      /require billingStore/,
    );
    expect(
      () =>
        // SAFETY: This intentionally invalid option shape exercises Bursar's runtime validation.
        new Bursar({
          creditStore,
          commerceOptions: { providerEnvironment: "test", providers: {} },
        } as BursarOptions),
    ).toThrow(/require billingStore/);
  });

  it("configures billing with the facade-owned credit provisioning capability", () => {
    const billingStore = testBillingStore({});
    const bursar = new Bursar({
      creditStore: testCreditStore({}),
      billingStore,
    });

    expect(bursar.billing).not.toBeNull();
    expect(bursar.billing?.hasProvisioning).toBe(true);
  });

  it("rejects mismatched credit and billing provider environments", () => {
    const creditStore = testCreditStore({
      providerEnvironment: "live",
    });
    const billingStore = testBillingStore({
      providerEnvironment: "test",
    });

    expect(
      () =>
        new Bursar({
          creditStore,
          billingStore,
          commerceOptions: { providerEnvironment: "test", providers: {} },
        }),
    ).toThrow(/must match/);
  });

  it("rejects stores and commerce configured for different tenants before opening a connection", () => {
    const options = { postgres: "postgres://unused", providerEnvironment: "test" } as const;
    const tenantId = "00000000-0000-0000-0000-00000000000a";
    const otherId = "00000000-0000-0000-0000-00000000000b";
    const creditStore = new PostgresStore({ ...options, tenantId });
    const otherStore = new PostgresBillingStore({ ...options, tenantId: otherId });
    const otherUsage = new PostgresStore({ ...options, tenantId: otherId });
    for (const creditsOptions of [{ analytics: otherUsage }, { usageStore: otherUsage }]) {
      expect(() => new Bursar({ creditStore, creditsOptions })).toThrow(/tenant IDs must match/);
    }
    expect(() => new Bursar({ creditStore, billingStore: otherStore })).toThrow(
      /tenant IDs must match/,
    );
    const billingStore = new PostgresBillingStore({ ...options, tenantId: tenantId.toUpperCase() });
    expect(() => new Bursar({ creditStore, billingStore })).not.toThrow();
    expect(
      () =>
        new Bursar({
          creditStore,
          billingStore,
          commerceOptions: { tenantId: otherId, providerEnvironment: "test", providers: {} },
        }),
    ).toThrow(/tenant IDs must match/);
  });

  it("routes provider events through the facade-owned billing service", async () => {
    const bursar = new Bursar({
      creditStore: testCreditStore({}),
      billingStore: testBillingStore({}),
    });
    const ingest = vi
      .spyOn(bursar.billing!, "ingestBillingEvent")
      .mockResolvedValue({ handled: true, action: "subscription_created" });
    const event: BillingEvent = {
      provider: "mock",
      eventId: "evt-1",
      eventType: "subscription.created",
      occurredAt: "2026-08-05T00:00:00Z",
    };

    await expect(bursar.ingestBillingEvent(event)).resolves.toEqual({
      handled: true,
      action: "subscription_created",
    });
    expect(ingest).toHaveBeenCalledWith(event);
  });

  it("emits typed errors from public facade operations", async () => {
    const creditStore = testCreditStore({
      getActiveCatalog: vi.fn().mockResolvedValue(null),
    });
    const bursar = new Bursar({ creditStore });

    await expect(bursar.catalog.getConfig()).rejects.toBeInstanceOf(CatalogNotLoadedError);
    await expect(
      bursar.ingestBillingEvent({
        provider: "mock",
        eventId: "evt-no-billing",
        eventType: "customer.created",
        occurredAt: "2026-08-05T00:00:00Z",
      }),
    ).rejects.toBeInstanceOf(CapabilityNotConfiguredError);
    expect(() => bursar.requireBilling()).toThrow(CapabilityNotConfiguredError);
    expect(() => bursar.requireCommerce()).toThrow(CommerceNotConfiguredError);
  });
});

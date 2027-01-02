import { describe, expect, it } from "vitest";
import { loadConfigFromDict } from "../src/config.js";
import { projectPublicAutoRechargeTerms, projectPublicOperationCosts } from "../src/index.js";

function fixture() {
  return {
    version: 1,
    catalog: { default_plan: "pro" },
    credits: { buckets: { purchased: { priority: 1 } }, default_bucket: "purchased" },
    entitlements: { features: { premium: { type: "boolean", default: false, expose: true } } },
    pricing: {
      operations: {
        fixed: { expose: "learn", measures: {}, dimensions: {} },
        variable: { expose: true, measures: { tokens: { unit: "token" } }, dimensions: {} },
        hidden: { measures: {}, dimensions: {} },
        denied: { expose: true, measures: {}, dimensions: {} },
      },
      rate_cards: {
        standard: {
          operations: {
            fixed: { charge: { type: "flat", amount: "1.234567" } },
            variable: { charge: { type: "per_unit", measure: "tokens", rate: "1" } },
            hidden: { charge: { type: "flat", amount: "9" } },
            denied: { charge: { type: "flat", amount: "4" } },
          },
        },
        discount: {
          extends: "standard",
          operations: { fixed: { charge: { type: "flat", amount: "0.000001" } } },
        },
      },
    },
    plans: {
      pro: {
        display_name: "Pro",
        rank: 1,
        rate_card: "discount",
        allowed_operations: ["fixed", "variable", "hidden"],
        features: {},
        quotas: {},
      },
      free: {
        display_name: "Free",
        rank: 0,
        rate_card: "standard",
        allowed_operations: "all",
        features: {},
        quotas: {},
      },
    },
    commerce: {
      providers: { stripe: { type: "stripe" } },
      offers: {
        pack: {
          type: "topup",
          display_name: "Pack",
          price: { amount_minor: 250, currency: "USD", tax_behavior: "exclusive" },
          providers: { stripe: { price_id: { test: "secret_test" } } },
          credits_per_unit: "12345678901234.123456",
          quantity: { minimum: 1, maximum: 3, default: 1 },
          bucket: "purchased",
          availability: { regions: ["US"] },
        },
        other: {
          type: "topup",
          display_name: "Other",
          price: { amount_minor: 100, currency: "USD" },
          providers: { stripe: { price_id: "secret_other" } },
          credits_per_unit: "1",
          quantity: { minimum: 1, maximum: 3, default: 1 },
          bucket: "purchased",
        },
      },
      auto_recharge: {
        eligible_topups: ["pack", "other"],
        balance_below: { minimum: "0", maximum: "10", default: "1.25" },
        quantity: { minimum: 1, maximum: 3, default: 2 },
        limits: {
          max_purchases: 5,
          window: { type: "rolling", duration: { unit: "day", count: 1 } },
          cooldown: { unit: "minute", count: 30 },
          max_consecutive_failures: 2,
        },
      },
    },
  };
}

describe("public catalog projections", () => {
  it("prices only fixed exposed operations for each eligible plan using its rate card", () => {
    const result = projectPublicOperationCosts(loadConfigFromDict(fixture()));
    expect(result).toEqual({
      pro: { learn: "0.000001", variable: null, denied: null },
      free: { learn: "1.234567", variable: null, denied: "4" },
    });
    expect(JSON.stringify(result)).not.toContain("hidden");
  });

  it("projects the actual default enrollment offer and exact total credits", () => {
    const config = loadConfigFromDict(fixture());
    const scope = { providers: ["stripe"], providerEnvironment: "test" as const };
    const terms = projectPublicAutoRechargeTerms(config, scope, { region: "US" });
    expect(terms).toEqual({
      topupKey: "pack",
      quantity: 2,
      credits: "24691357802468.246912",
      amountMinor: 500,
      currency: "USD",
      taxBehavior: "exclusive",
      thresholdCredits: "1.25",
      maxPurchases: 5,
      limitWindow: { type: "rolling", unit: "day", count: 1 },
      cooldown: { unit: "minute", count: 30 },
      maxConsecutiveFailures: 2,
    });
    expect(JSON.stringify(terms)).not.toContain("secret");
    expect(projectPublicAutoRechargeTerms(config, scope, { region: "CA" })).toBeNull();
    expect(
      projectPublicAutoRechargeTerms(
        config,
        { ...scope, providerEnvironment: "live" },
        { region: "US" },
      ),
    ).toBeNull();
    expect(
      projectPublicAutoRechargeTerms(config, { ...scope, providers: ["other"] }, { region: "US" }),
    ).toBeNull();
    expect(
      projectPublicAutoRechargeTerms(
        { ...config, commerce: { ...config.commerce, autoRecharge: undefined } },
        scope,
      ),
    ).toBeNull();
  });

  it("projects calendar limits and rejects an unsafe minor-unit total", () => {
    const config = loadConfigFromDict(fixture());
    const recharge = config.commerce.autoRecharge!;
    recharge.limits.window = { type: "calendar", unit: "month", count: 2, timezone: "UTC" };
    const scope = { providers: ["stripe"], providerEnvironment: "test" as const };
    const availability = { region: "US" };
    expect(projectPublicAutoRechargeTerms(config, scope, availability)?.limitWindow).toEqual({
      type: "calendar",
      unit: "month",
      count: 2,
      timezone: "UTC",
    });
    // Parsed configurations normally reject unsafe maximum charges. Guard the
    // projection as well if a caller mutates a parsed config after validation.
    config.commerce.offers.pack!.price.amountMinor = Number.MAX_SAFE_INTEGER;
    expect(projectPublicAutoRechargeTerms(config, scope, availability)).toBeNull();
  });
});

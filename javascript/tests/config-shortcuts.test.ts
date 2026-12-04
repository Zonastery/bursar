import { describe, expect, it } from "vitest";
import { canonicalBursarConfigDict } from "../src/config.js";
import { normalizeConfig } from "../src/config/normalize.js";
import { ConfigError } from "../src/errors.js";
import { PricingEngine } from "../src/engine.js";
import type { JsonObject } from "../src/shared/json.js";

const starter = {
  version: 1,
  catalog: { default_plan: "free" },
  credits: { on_signup: null },
  plans: { free: { display_name: "Free", allowed_operations: ["report"] } },
  pricing: {
    operations: { report: { charge: { type: "flat", amount: "2" } } },
    rate_cards: { custom: { operations: {} } },
  },
};

describe("configuration shortcuts", () => {
  it("accepts operation identifiers that are inherited Object property names", () => {
    const input = {
      ...starter,
      plans: { free: { display_name: "Free", allowed_operations: ["constructor"] } },
      pricing: {
        operations: { constructor: { charge: { type: "flat", amount: "2" } } },
        rate_cards: { custom: { operations: {} } },
      },
    };
    expect(
      PricingEngine.fromDict(input).calculate({ operation: "constructor" }).total.toString(),
    ).toBe("2");
  });

  it("leaves caller input unchanged and round-trips canonical output", () => {
    const input = structuredClone(starter);
    const before = structuredClone(input);
    const canonical = canonicalBursarConfigDict(input);
    expect(input).toEqual(before);
    expect(canonicalBursarConfigDict(canonical)).toEqual(canonical);
  });

  it("reports non-JSON programmatic input as a ConfigError", () => {
    expect(() => canonicalBursarConfigDict({ version: 1, credits: {}, extra: undefined })).toThrow(
      ConfigError,
    );
  });

  it("infers the sole named card and treats null signup as omitted", () => {
    const config = canonicalBursarConfigDict(starter);
    expect(config.plans?.free?.rate_card).toBe("custom");
    expect(
      canonicalBursarConfigDict({
        ...starter,
        plans: { free: { ...starter.plans.free, rate_card: null } },
      }),
    ).toEqual(config);
    expect(config.credits?.grant_programs).toEqual({});
    expect(canonicalBursarConfigDict(config)).toEqual(config);
  });
  it("requires card selection with multiple cards and respects explicit inherited prices", () => {
    const priced = { unmatched: { action: "charge", charge: { type: "flat", amount: "3" } } };
    const source = {
      ...starter,
      pricing: {
        ...starter.pricing,
        rate_cards: {
          basic: { operations: {} },
          premium: { extends: "basic", operations: { report: priced } },
          other: { operations: {} },
        },
      },
    };
    expect(() => canonicalBursarConfigDict(source)).toThrow();
    const config = canonicalBursarConfigDict({
      ...source,
      plans: { free: { ...starter.plans.free, rate_card: "premium" } },
    });
    const engine = PricingEngine.fromDict(config);
    expect(
      engine.calculate({ operation: "report" }, { rateCard: "premium" }).total.toString(),
    ).toBe("3");
    expect(engine.calculate({ operation: "report" }, { rateCard: "other" }).total.toString()).toBe(
      "2",
    );
  });
  it("rejects an inline charge that conflicts with a root card", () => {
    const conflict = {
      ...starter,
      pricing: {
        ...starter.pricing,
        rate_cards: { custom: { operations: { report: { unmatched: { action: "reject" } } } } },
      },
    };
    expect(() => canonicalBursarConfigDict(conflict)).toThrow(
      "pricing.operations.report.charge conflicts with pricing.rate_cards.custom.operations.report",
    );
  });

  it("infers Stripe references and rejects irrelevant fields", () => {
    const commerce = {
      providers: { stripe: { type: "stripe" } },
      offers: {
        pack: {
          type: "topup",
          display_name: "Pack",
          price: { amount_minor: 100, currency: "USD" },
          credits_per_unit: "10",
          bucket: "default",
          providers: { stripe: { price_id: "price_1" } },
        },
      },
    };
    const config = canonicalBursarConfigDict({ ...starter, commerce });
    expect(config.commerce?.offers?.pack?.providers.stripe?.type).toBe("stripe_price");
    const invalid = {
      ...commerce,
      offers: { pack: { ...commerce.offers.pack, providers: { stripe: { product_id: "wrong" } } } },
    };
    expect(() => canonicalBursarConfigDict({ ...starter, commerce: invalid })).toThrow();
  });

  it("binds commerce provider identifiers to the selected environment", () => {
    const input: JsonObject = {
      commerce: {
        providers: { stripe: { type: "stripe" } },
        offers: {
          monthly: { providers: { stripe: { price_id: "price_test" } } },
          noProviderReferences: "invalid offer",
          invalidProviderReferences: { providers: "invalid providers" },
          invalidReference: { providers: { stripe: "invalid reference" } },
        },
      },
    };
    const normalized = normalizeConfig(input, "live");
    expect(normalized.commerce).toMatchObject({
      offers: {
        monthly: {
          providers: { stripe: { price_id: { live: "price_test" } } },
        },
      },
    });
  });

  it("guards malformed optional config objects during normalization", () => {
    const invalidPlan: JsonObject = { plans: { ignored: "invalid plan" } };
    expect(normalizeConfig(invalidPlan).plans).toEqual(invalidPlan.plans);

    const invalidRateCard: JsonObject = {
      pricing: {
        operations: { chat: { charge: { type: "flat", amount: "1" } } },
        rate_cards: { invalid: "invalid card" },
      },
    };
    expect(() => normalizeConfig(invalidRateCard)).toThrow(
      "pricing.rate_cards.invalid must be an object",
    );
  });

  it("rejects ambiguous signup and rate-card shorthand", () => {
    // @ts-expect-error Invalid environments must also be rejected for untyped callers.
    expect(() => normalizeConfig({}, "staging")).toThrow("invalid provider environment");

    const missingDefaultBucket: JsonObject = {
      credits: { buckets: { bonus: { priority: 1 } }, on_signup: "10" },
    };
    expect(() => normalizeConfig(missingDefaultBucket)).toThrow(
      "credits.on_signup requires credits.default_bucket",
    );

    const conflictingSignupGrant: JsonObject = {
      credits: {
        default_bucket: "default",
        on_signup: "10",
        grant_programs: { welcome: { trigger: "account_created" } },
      },
    };
    expect(() => normalizeConfig(conflictingSignupGrant)).toThrow(
      "credits.on_signup conflicts with an account_created grant program",
    );

    const invalidRateCard: JsonObject = {
      pricing: {
        operations: { chat: { charge: { type: "flat", amount: "1" } } },
        rate_cards: { standard: { operations: "invalid" } },
      },
    };
    expect(() => normalizeConfig(invalidRateCard)).toThrow(
      "pricing.rate_cards.standard.operations must be an object",
    );
  });
});

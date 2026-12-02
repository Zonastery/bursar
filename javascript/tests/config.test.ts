import { describe, expect, it } from "vitest";

import {
  type BursarConfigData,
  canonicalBursarConfigDict,
  canonicalCatalogRolloutDict,
  loadCatalogRollout,
  loadConfigFromDict,
  validateCatalogRollout,
} from "../src/config.js";
import { projectPublicCatalog } from "../src/catalog.js";
import { ConfigError } from "../src/errors.js";
import type { JsonObject } from "../src/shared/json.js";

type BaseConfig = ReturnType<typeof baseConfig>;

interface TestFeatureDefinition {
  type: string;
  default?: boolean | number | string;
  minimum?: number;
  maximum?: number;
  pattern?: string;
  values?: string[];
}

interface TestFeatureDefinitions {
  [key: string]: TestFeatureDefinition;
}

interface TestMatcher {
  op: string;
  value?: string;
  gte?: string;
}

interface TestMatcherContainer {
  model: TestMatcher;
}

interface MutableGiftedBucket {
  expiry: {
    type: string;
    at?: string;
  };
}

export const baseConfig = () =>
  ({
    version: 1,
    catalog: { default_plan: "pro" },
    pricing: {
      operations: {
        completion: {
          measures: {
            input_tokens: { unit: "token" },
            output_tokens: { unit: "token", required: false },
          },
          dimensions: { model: { type: "string" } },
        },
        image: {
          measures: { images: { unit: "image" } },
          dimensions: {},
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
              unmatched: {
                action: "charge",
                charge: {
                  type: "sum",
                  components: [
                    {
                      type: "per_unit",
                      measure: "input_tokens",
                      rate: "1.000000",
                    },
                    {
                      type: "per_unit",
                      measure: "output_tokens",
                      rate: "1.000000",
                    },
                  ],
                },
              },
            },
          },
        },
      },
    },
    credits: {
      buckets: {
        gifted: {
          priority: 10,
          expiry: {
            type: "after_grant",
            interval: { unit: "day", count: 7 },
            timezone: "UTC",
          },
        },
        purchased: { priority: 20 },
      },
      default_bucket: "purchased",
      policies: {
        prepaid: { type: "prepaid" },
        invoice: { type: "credit_line", limit: "500" },
      },
    },
    entitlements: {
      features: {
        tutor_chat: { type: "boolean", default: false },
        access_level: {
          type: "enum",
          values: ["basic", "full"],
          default: "basic",
        },
      },
    },
    admission: {
      policies: {
        interactive: {
          max_in_flight: 5,
          operations: { completion: { max_in_flight: 2 } },
        },
      },
    },
    plans: {
      pro: {
        display_name: "Pro",
        rank: 1,
        rate_card: "standard",
        allowed_operations: ["completion"],
        features: { tutor_chat: true, access_level: "full" },
        credit_allowance: {
          amount: "10.000000",
          priority: 15,
          window: { type: "calendar", unit: "month", timezone: "UTC" },
        },
        quotas: {
          token_budget: {
            operation: "completion",
            measure: "input_tokens",
            limit: "1000.000000",
            window: {
              type: "rolling",
              duration: { unit: "day", count: 30 },
            },
            enforcement: "block",
            emit_at_percent: [80, 100],
          },
        },
        credit_policy: "invoice",
        admission_policy: "interactive",
      },
    },
  }) satisfies BursarConfigData;

describe("typed v1 config", () => {
  it.each([Number.NaN, Number.POSITIVE_INFINITY])(
    "rejects non-finite programmatic numbers (%s)",
    (value) => {
      const config = baseConfig();
      config.admission.policies.interactive.max_in_flight = value;

      expect(() => loadConfigFromDict(config)).toThrow(ConfigError);
    },
  );

  it("rejects the removed catalog activation field", () => {
    const config = {
      ...baseConfig(),
      catalog: { activation: { mode: "on_publish" } },
    };

    expect(() => loadConfigFromDict(config)).toThrow(/unknown field/);
  });

  it("accepts and canonicalizes the typed catalog", () => {
    const parsed = loadConfigFromDict(baseConfig());
    expect(parsed.plans.pro!.creditAllowance?.amount.toString()).toBe("10");
    expect(parsed.plans.pro!.creditAllowance?.priority).toBe(15);
    expect(parsed.plans.pro!.evolution.defaultRollout).toBe("immediate");
    const canonical = canonicalBursarConfigDict(baseConfig());
    expect(canonical).toMatchObject({
      credits: { policies: { invoice: { type: "credit_line", limit: "500" } } },
    });
  });

  it("supports new-assignments-only defaults and strict release overrides", () => {
    const config = baseConfig();
    Object.assign(config.plans.pro, {
      evolution: { default_rollout: "new_assignments_only" },
    });
    const parsed = loadConfigFromDict(config);
    expect(parsed.plans.pro!.evolution.defaultRollout).toBe("new_assignments_only");

    const rollout = loadCatalogRollout({
      plans: { pro: { effective: "immediate", include_pinned: true } },
    });
    expect(validateCatalogRollout(parsed, rollout)).toEqual({
      plans: { pro: { effective: "immediate", includePinned: true } },
    });
    expect(() =>
      loadCatalogRollout({
        plans: { pro: { effective: "immediate", includePinned: false } },
        unexpected: true,
      }),
    ).toThrow(/unknown field/);
    expect(() =>
      validateCatalogRollout(
        parsed,
        loadCatalogRollout({
          plans: { enterprise: { effective: "immediate" } },
        }),
      ),
    ).toThrow(/unknown plan/);
  });

  it("strictly validates both rollout field spellings before publishing", () => {
    const expected = { plans: { pro: { effective: "immediate", include_pinned: true } } };
    expect(
      canonicalCatalogRolloutDict({
        plans: { pro: { effective: "immediate", includePinned: true } },
      }),
    ).toEqual(expected);
    expect(
      canonicalCatalogRolloutDict({
        plans: { pro: { effective: "immediate", include_pinned: true } },
      }),
    ).toEqual(expected);
    for (const plan of [
      { effective: "immediate", includePinned: true, include_pinned: true },
      { effective: "immediate", includePinned: true, typo: true },
    ]) {
      expect(() => loadCatalogRollout({ plans: { pro: plan } })).toThrow(ConfigError);
      expect(() => canonicalCatalogRolloutDict({ plans: { pro: plan } })).toThrow(ConfigError);
    }
    expect(() =>
      loadCatalogRollout({ plans: { Pro: { effective: "immediate", includePinned: true } } }),
    ).toThrow(ConfigError);
  });

  it("rejects next-renewal evolution for a plan without a subscription offer", () => {
    const config = baseConfig();
    Object.assign(config.plans.pro, {
      evolution: { default_rollout: "next_renewal" },
    });
    expect(() => loadConfigFromDict(config)).toThrow(/requires a subscription offer/);
  });

  it("rejects the removed accounting knob and requires an explicit default plan", () => {
    const config = baseConfig();
    Object.assign(config.credits, {
      accounting: {
        unit: "credit",
        scale: 6,
        rounding: "half_up",
      },
    });
    expect(() => loadConfigFromDict(config)).toThrow(/unknown field/);

    const missingDefault = baseConfig();
    // SAFETY: Removing catalog is the invalid input this test is designed to exercise.
    delete (missingDefault as Partial<typeof missingDefault>).catalog;
    expect(() => loadConfigFromDict(missingDefault)).toThrow(/default_plan is required/);
  });

  it("reports selected union errors for multiple offers independently", () => {
    const invalid = {
      version: 1,
      unexpected: true,
      commerce: {
        offers: {
          sub: { type: "subscription", credits_per_unit: "10" },
          pack: { type: "topup", plan: "free" },
        },
      },
    };
    try {
      loadConfigFromDict(invalid);
      throw new Error("expected failure");
    } catch (error) {
      expect(String(error)).toContain("/commerce/offers/sub.plan is required");
      expect(String(error)).toContain("/commerce/offers/pack.credits_per_unit is required");
      expect(String(error)).toContain("unknown field 'unexpected'");
      expect(String(error)).not.toContain("/commerce/offers/sub.credits_per_unit is required");
      expect(String(error)).not.toContain("/commerce/offers/pack.plan is required");
    }
  });

  it("projects public plans and prices without provider identifiers", () => {
    const base = baseConfig();
    const config = {
      ...base,
      catalog: { default_plan: "pro" },
      credits: {
        ...base.credits,
        display: { currency: "USD", units_per_major: "1000" },
      },
      commerce: {
        providers: { stripe: { type: "stripe" } },
        offers: {
          pro_monthly: {
            type: "subscription",
            display_name: "Pro monthly",
            plan: "pro",
            billing_interval: { unit: "month", count: 1 },
            price: { amount_minor: 1900, currency: "USD" },
            providers: {
              stripe: { type: "stripe_price", price_id: "price_secret" },
            },
          },
        },
      },
    };

    const projected = projectPublicCatalog(loadConfigFromDict(config));

    expect(projected.defaultPlan).toBe("pro");
    expect(projected.creditDisplay).toEqual({
      currency: "USD",
      unitsPerMajor: "1000",
    });
    expect(projected.plans[0]?.allowance?.priority).toBe(15);
    expect(projected.plans[0]?.offers[0]).toMatchObject({
      key: "pro_monthly",
      price: { amountMinor: 1900, currency: "USD" },
    });
    expect(JSON.stringify(projected)).not.toContain("price_secret");
  });

  it("scopes sorted offers and topups to registered providers and environment", () => {
    const base = baseConfig();
    const subscription = (id: JsonObject, sortOrder: number) => ({
      type: "subscription",
      display_name: "Pro",
      plan: "pro",
      sort_order: sortOrder,
      billing_interval: { unit: "month", count: 1 },
      price: { amount_minor: 1000, currency: "USD" },
      providers: id,
    });
    const topup = (id: JsonObject, sortOrder: number) => ({
      type: "topup",
      display_name: "Pack",
      sort_order: sortOrder,
      price: { amount_minor: 500, currency: "USD" },
      providers: id,
      credits_per_unit: "10",
      bucket: "purchased",
    });
    const config = loadConfigFromDict({
      ...base,
      plans: { ...base.plans, pro: { ...base.plans.pro, rank: 4, tier: 2 } },
      commerce: {
        providers: { dodo: { type: "dodo" }, stripe: { type: "stripe" } },
        offers: {
          a_test: subscription({ dodo: { product_id: { test: "test_sub" } } }, 0),
          b_live: subscription({ dodo: { product_id: { live: "live_sub" } } }, 1),
          c_other: subscription({ stripe: { price_id: { live: "stripe_sub" } } }, 2),
          a_pack_test: topup({ dodo: { product_id: { test: "test_pack" } } }, 0),
          b_pack_live: topup({ dodo: { product_id: { live: "live_pack" } } }, 1),
        },
      },
    });
    const live = projectPublicCatalog(config, {
      providers: ["dodo"],
      providerEnvironment: "live",
    });
    expect(live.plans[0]).toMatchObject({ rank: 4, tier: 2 });
    expect(live.plans[0]?.offers.map((offer) => offer.key)).toEqual(["b_live"]);
    expect(live.topups.map((offer) => offer.key)).toEqual(["b_pack_live"]);
    const test = projectPublicCatalog(config, {
      providers: ["dodo"],
      providerEnvironment: "test",
    });
    expect(test.plans[0]?.offers.map((offer) => offer.key)).toEqual(["a_test"]);
    expect(test.topups.map((offer) => offer.key)).toEqual(["a_pack_test"]);
    const all = projectPublicCatalog(config);
    expect(all.plans[0]?.offers.map((offer) => offer.key)).toEqual(["a_test", "b_live", "c_other"]);
    expect(all.topups.map((offer) => offer.key)).toEqual(["a_pack_test", "b_pack_live"]);
    expect(JSON.stringify(live)).not.toContain("live_sub");
  });

  it("allows partial rate cards for unused operations", () => {
    const parsed = loadConfigFromDict(baseConfig());
    expect(parsed.pricing?.rateCards.standard!.operations.image).toBeUndefined();
  });

  it("requires pricing for every operation enabled by a plan", () => {
    const config = baseConfig();
    config.plans.pro.allowed_operations.push("image");
    expect(() => loadConfigFromDict(config)).toThrow(/without pricing/);
  });

  it("validates feature references and values", () => {
    const config = baseConfig();
    config.plans.pro.features.access_level = "enterprise";
    expect(() => loadConfigFromDict(config)).toThrow(ConfigError);
  });

  it("enforces feature types, integer bounds, and string patterns", () => {
    const config = baseConfig();
    // SAFETY: The fixture adds feature definitions that are intentionally outside the base fixture type.
    const featureDefinitions = config.entitlements.features as TestFeatureDefinitions;
    // SAFETY: The fixture adds plan feature keys that are intentionally outside the base fixture type.
    const planFeatures = config.plans.pro.features as Record<string, boolean | number | string>;
    featureDefinitions.agent_limit = {
      type: "integer",
      default: 1,
      minimum: 1,
      maximum: 10,
    };
    featureDefinitions.support_tier = {
      type: "string",
      default: "standard",
      pattern: "^(standard|priority)$",
    };
    planFeatures.tutor_chat = "yes";
    planFeatures.agent_limit = 99;
    planFeatures.support_tier = "unknown";

    expect(() => loadConfigFromDict(config)).toThrow(/tutor_chat.*boolean/);
    planFeatures.tutor_chat = true;
    expect(() => loadConfigFromDict(config)).toThrow(/agent_limit.*maximum/);
    planFeatures.agent_limit = 5;
    expect(() => loadConfigFromDict(config)).toThrow(/support_tier.*pattern/);
  });

  it("validates default-bucket, policy, and allowance references", () => {
    const config = baseConfig();
    config.credits.default_bucket = "typo";
    expect(() => loadConfigFromDict(config)).toThrow(/default_bucket/);

    const creditPolicy = baseConfig();
    creditPolicy.plans.pro.credit_policy = "typo";
    expect(() => loadConfigFromDict(creditPolicy)).toThrow(/credit_policy/);

    const admissionPolicy = baseConfig();
    admissionPolicy.plans.pro.admission_policy = "typo";
    expect(() => loadConfigFromDict(admissionPolicy)).toThrow(/admission_policy/);

    const allowance = baseConfig();
    // SAFETY: Removing default_bucket is the invalid input this test is designed to exercise.
    delete (allowance.credits as Partial<typeof allowance.credits>).default_bucket;
    expect(() => loadConfigFromDict(allowance)).toThrow(
      /credit_allowance requires credits.default_bucket/,
    );

    const priorityConflict = baseConfig();
    priorityConflict.plans.pro.credit_allowance.priority = 10;
    expect(() => loadConfigFromDict(priorityConflict)).toThrow(
      /credit_allowance.priority conflicts/,
    );

    const missingPriority = baseConfig();
    // SAFETY: Removing priority is the invalid input this test is designed to exercise.
    delete (
      missingPriority.plans.pro.credit_allowance as Partial<{
        priority: number;
      }>
    ).priority;
    expect(() => loadConfigFromDict(missingPriority)).toThrow(/priority/);
  });

  it("requires matcher operators to match their dimension type", () => {
    const config = baseConfig();
    // SAFETY: The matcher fixture is intentionally mutated to an invalid operator shape.
    const when = config.pricing.rate_cards.standard.operations.completion.rules[0]!
      .when as TestMatcherContainer;
    when.model = {
      op: "range",
      gte: "1",
    };
    expect(() => loadConfigFromDict(config)).toThrow(/range matcher requires a number dimension/);
  });

  it("normalizes exact decimal strings for number-dimension matchers", () => {
    const base = baseConfig();
    const config = {
      ...base,
      pricing: {
        ...base.pricing,
        operations: {
          ...base.pricing.operations,
          completion: {
            ...base.pricing.operations.completion,
            dimensions: {
              ...base.pricing.operations.completion.dimensions,
              model: { type: "number" as const },
            },
          },
        },
      },
    };
    // SAFETY: The matcher fixture is intentionally mutated to exercise number normalization.
    const when = config.pricing.rate_cards.standard.operations.completion.rules[0]!
      .when as TestMatcherContainer;
    when.model = { op: "eq", value: "1.5" };

    const parsed = loadConfigFromDict(config);
    const matcher = parsed.pricing?.rateCards.standard!.operations.completion!.rules[0]!.when.model;

    expect(matcher?.op).toBe("eq");
    if (matcher?.op === "eq") expect(matcher.value.toString()).toBe("1.5");
  });

  it("requires compatible provider references", () => {
    const config = {
      ...baseConfig(),
      commerce: {
        providers: { stripe: { type: "stripe" } },
        offers: {
          pro_monthly: {
            type: "subscription",
            display_name: "Pro monthly",
            price: { amount_minor: 1200, currency: "USD" },
            providers: {
              stripe: {
                type: "dodo_product",
                product_id: "product_wrong_provider",
              },
            },
            plan: "pro",
            billing_interval: { unit: "month" },
          },
        },
      },
    };
    expect(() => loadConfigFromDict(config)).toThrow(/incompatible provider reference/);
  });

  it("requires version explicitly", () => {
    const config = baseConfig();
    // SAFETY: Removing version is the invalid input this test is designed to exercise.
    delete (config as Partial<BaseConfig>).version;
    expect(() => loadConfigFromDict(config)).toThrow(ConfigError);
  });

  it("validates RFC 3339 timestamps declared by the JSON Schema", () => {
    const config = baseConfig();
    // SAFETY: The fixture replaces the after-grant expiry with a fixed-at test shape.
    const gifted = config.credits.buckets.gifted as MutableGiftedBucket;
    gifted.expiry = { type: "fixed_at", at: "2026-02-30T25:61:00Z" };
    expect(() => loadConfigFromDict(config)).toThrow(ConfigError);

    gifted.expiry = { type: "fixed_at", at: "2028-02-29T23:59:59Z" };
    expect(() => loadConfigFromDict(config)).not.toThrow();
  });
});

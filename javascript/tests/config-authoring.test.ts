import { describe, expect, it } from "vitest";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { canonicalBursarConfigDict } from "../src/config.js";
import { loadConfigFile, loadRawConfigFile } from "../src/load-config-file.js";
import { normalizeConfig } from "../src/config/normalize.js";
import { PricingEngine } from "../src/engine.js";
import Ajv2020 from "ajv/dist/2020.js";
import schema from "../src/generated/canonical-config.schema.json" with { type: "json" };

const starter = {
  version: 1,
  catalog: { default_plan: "free" },
  credits: { on_signup: "20" },
  pricing: { operations: { export_report: { charge: { type: "flat", amount: "2" } } } },
  plans: { free: { display_name: "Free", allowed_operations: ["export_report"] } },
};

describe("config authoring", () => {
  it("normalizes plan concurrency shorthand without changing the source", () => {
    const source = { ...starter, plans: { free: { ...starter.plans.free, concurrency: 3 } } };
    const result = canonicalBursarConfigDict(source);
    expect(result.plans?.free?.concurrency).toEqual({ max_in_flight: 3, operations: {} });
    expect(source.plans.free.concurrency).toBe(3);
    expect(() =>
      canonicalBursarConfigDict({
        ...source,
        plans: { free: { ...source.plans.free, concurrency: 0 } },
      }),
    ).toThrow();
  });
  it("expresses decimal sign and stored precision constraints in the schema alone", () => {
    const ajv = new Ajv2020({ strict: false });
    const positive = [
      schema.$defs.PerUnitCharge.properties.unit_size,
      schema.$defs.PackageCharge.properties.units,
      schema.$defs.GraduatedTier.properties.up_to,
      schema.$defs.CreditDisplay.properties.units_per_major,
      schema.$defs.PlanDefinition.properties.credit_line,
      schema.$defs.GrantAward.properties.amount,
      schema.$defs.CycleGrant.properties.amount,
      schema.$defs.TopupOffer.properties.credits_per_unit,
    ].map((field) => ajv.compile(field));
    for (const validate of positive) {
      for (const value of ["-1", "-0", "0", "0.0000000"]) expect(validate(value)).toBe(false);
      for (const value of ["1", "0.000001", "2.3000000"]) expect(validate(value)).toBe(true);
    }
    const nonnegative = [
      schema.$defs.FlatCharge.properties.amount,
      schema.$defs.PerUnitCharge.properties.rate,
      schema.$defs.PackageCharge.properties.amount,
      schema.$defs.GraduatedTier.properties.rate,
      schema.$defs.CreditAllowance.properties.amount,
      schema.$defs.QuotaDefinition.properties.limit,
      ...Object.values(schema.$defs.DecimalRange.properties),
    ].map((field) => ajv.compile(field));
    for (const validate of nonnegative) {
      for (const value of ["-1", "-0.000001"]) expect(validate(value)).toBe(false);
      for (const value of ["-0", "-0.0000000", "0", "0.000001", "2"])
        expect(validate(value)).toBe(true);
    }
    const stored = ajv.compile(schema.$defs.GrantAward.properties.amount);
    expect(stored("0.0000001")).toBe(false);
    expect(stored("100000000000000")).toBe(false);
    expect(ajv.compile(schema.$defs.PerUnitCharge.properties.rate)("0.0000001")).toBe(true);
    const negativeZero = structuredClone(starter);
    negativeZero.pricing.operations.export_report.charge.amount = "-0.000";
    expect(
      canonicalBursarConfigDict(negativeZero).pricing?.rate_cards?.standard?.operations
        ?.export_report?.charge,
    ).toMatchObject({ amount: "0" });
  });

  it("compiles the starter to a replay-safe durable catalog", () => {
    const result = canonicalBursarConfigDict(starter);
    expect(result.version).toBe(1);
    expect(result.plans?.free?.allowed_operations).toEqual(["export_report"]);
    expect(result.plans?.free?.rank).toBe(0);
    expect(result.credits!.grant_programs?.signup?.idempotency_scope).toBe("subject");
    expect(result.pricing?.operations.export_report?.measures).toEqual({
      jobs: { unit: "job", default: "1" },
    });
  });
  it("preserves rank", () => {
    const source = { ...starter, plans: { free: { ...starter.plans.free, rank: 8 } } };
    expect(canonicalBursarConfigDict(source).plans?.free?.rank).toBe(8);
  });
  it.each(["all", "none"] as const)("roundtrips scalar access %s", (access) => {
    const source = {
      ...starter,
      plans: { free: { display_name: "Free", allowed_operations: access } },
    };
    const canonical = canonicalBursarConfigDict(source);
    expect(canonical.plans?.free?.allowed_operations).toBe(access);
    expect(canonical.plans?.free).not.toHaveProperty("operation_access");
    expect(canonicalBursarConfigDict(canonical)).toEqual(canonical);
  });
  it("rejects empty access lists and internal markers", () => {
    expect(() =>
      canonicalBursarConfigDict({
        ...starter,
        plans: { free: { display_name: "Free", allowed_operations: [] } },
      }),
    ).toThrow();
    expect(() =>
      canonicalBursarConfigDict({
        ...starter,
        plans: { free: { display_name: "Free", operation_access: "all" } },
      }),
    ).toThrow();
  });
  it("requires pricing when all operations are allowed", () => {
    const { pricing: _pricing, ...withoutPricing } = starter;
    const source = {
      ...withoutPricing,
      plans: { free: { display_name: "Free", allowed_operations: "all" } },
    };
    expect(() => canonicalBursarConfigDict(source)).toThrow(
      /plans\.free\.allowed_operations.*pricing/,
    );
    expect(() =>
      canonicalBursarConfigDict({ ...source, plans: { free: { display_name: "Free" } } }),
    ).not.toThrow();
  });
  it("requires authored metered measures unless explicitly optional", () => {
    const operation = {
      measures: { items: { unit: "item" } },
      charge: { type: "per_unit", measure: "items", rate: "2" },
    };
    const source = { ...starter, pricing: { operations: { export_report: operation } } };
    const engine = PricingEngine.fromDict(source);
    expect(() => engine.calculate({ operation: "export_report" })).toThrow(
      /requires usage measure/,
    );
    expect(
      engine.calculate({ operation: "export_report", measures: { items: 0 } }).total.isZero(),
    ).toBe(true);
    const optional = {
      ...source,
      pricing: {
        operations: {
          export_report: { ...operation, measures: { items: { unit: "item", default: "0" } } },
        },
      },
    };
    expect(
      PricingEngine.fromDict(optional).calculate({ operation: "export_report" }).total.isZero(),
    ).toBe(true);
  });
  it("reports malformed quotas and inline price paths as config errors", () => {
    expect(() =>
      canonicalBursarConfigDict({
        ...starter,
        plans: {
          free: {
            ...starter.plans.free,
            quotas: { export_report: { operation: [], limit: 1, window: "month" } },
          },
        },
      }),
    ).toThrow();
    expect(() =>
      canonicalBursarConfigDict({
        ...starter,
        pricing: {
          operations: {
            export_report: { charge: { type: "per_unit", measure: "missing", rate: 1 } },
          },
        },
      }),
    ).toThrow(/pricing\.operations\.export_report\.charge/);
    expect(() =>
      canonicalBursarConfigDict({
        ...starter,
        pricing: { operations: { export_report: { charge: 0.5 } } },
      }),
    ).toThrow(/write decimals as strings/);
  });
  it("normalizes numeric scalar and list matchers before dimension parsing", () => {
    const config = {
      ...starter,
      pricing: {
        operations: {
          export_report: {
            dimensions: { code: "number" },
            rules: [
              { when: { code: [2, 3] }, charge: 5 },
              { when: { code: 4 }, charge: 6 },
            ],
            charge: 1,
          },
        },
      },
    };
    const engine = PricingEngine.fromDict(config);
    expect(
      engine.calculate({ operation: "export_report", dimensions: { code: 3 } }).total.toString(),
    ).toBe("5");
    expect(
      engine.calculate({ operation: "export_report", dimensions: { code: 4 } }).total.toString(),
    ).toBe("6");
  });
});

describe("provider environment bindings", () => {
  it("keeps authored bindings and resolves only at use", async () => {
    const { resolveProviderId } = await import("../src/config/parse-commerce.js");
    const mapping = { test: "price_test", live: "price_live" };
    expect(resolveProviderId(mapping, "test")).toBe("price_test");
    expect(resolveProviderId(mapping, "live")).toBe("price_live");
    expect(() => resolveProviderId(mapping, "sandbox")).toThrow(/sandbox/);
    const fixture = await loadRawConfigFile("../tests/parity/provider_environment_bindings.json");
    expect(normalizeConfig({ ...starter, ...fixture }, "test").commerce).toEqual(fixture.commerce);
  });
});

describe("durable provider bindings", () => {
  const config = {
    ...starter,
    commerce: {
      providers: { stripe: { type: "stripe" } },
      offers: {
        monthly: {
          type: "subscription",
          display_name: "Monthly",
          plan: "free",
          billing_interval: { unit: "month" },
          price: { amount_minor: 100, currency: "USD" },
          providers: { stripe: { price_id: { test: "price_test", live: "price_live" } } },
        },
        pack: {
          type: "topup",
          display_name: "Pack",
          credits_per_unit: "10",
          bucket: "default",
          price: { amount_minor: 100, currency: "USD" },
          providers: { stripe: { price_id: { test: "pack_test", live: "pack_live" } } },
        },
      },
    },
  };
  it("uses immediate Paddle defaults and rejects explicitly scheduled policies", () => {
    const source = structuredClone(config);
    Object.assign(source.commerce.providers, { paddle: { type: "paddle" } });
    const parsed = canonicalBursarConfigDict(source);
    expect(parsed.commerce?.subscription_changes).toMatchObject({
      upgrade: { effective: "immediate", proration: "prorated" },
      downgrade: { effective: "immediate", proration: "prorated" },
      lateral: { effective: "immediate", proration: "prorated" },
      cadence_change: { effective: "immediate", proration: "prorated" },
    });
    expect(() =>
      canonicalBursarConfigDict({
        ...source,
        commerce: {
          ...source.commerce,
          subscription_changes: { downgrade: { effective: "renewal", proration: "none" } },
        },
      }),
    ).toThrow(/subscription_changes\.downgrade.*Paddle provider 'paddle'.*effective: immediate/);
  });
  it("preserves mapped IDs and scalar provenance through the Node file loader", async () => {
    const directory = mkdtempSync(join(tmpdir(), "bursar-bindings-"));
    const path = join(directory, "catalog.json");
    try {
      writeFileSync(path, JSON.stringify(config));
      const fromTest = await loadConfigFile(path, "test");
      expect(canonicalBursarConfigDict(fromTest, "live")).toEqual(fromTest);
      expect(fromTest.commerce?.offers?.monthly?.providers.stripe).toMatchObject({
        price_id: { test: "price_test", live: "price_live" },
      });
      const scalar = structuredClone(config);
      Object.assign(scalar.commerce.offers.monthly.providers.stripe, { price_id: "test_only" });
      writeFileSync(path, JSON.stringify(scalar));
      const testOnly = await loadConfigFile(path, "test");
      expect(
        canonicalBursarConfigDict(testOnly, "live").commerce?.offers?.monthly?.providers.stripe,
      ).toMatchObject({ price_id: { test: "test_only" } });
    } finally {
      rmSync(directory, { recursive: true, force: true });
    }
  });
  it("retains every mapping through compilation in either namespace", () => {
    const first = canonicalBursarConfigDict(config, "test");
    const second = canonicalBursarConfigDict(first, "live");
    expect(second).toEqual(first);
    expect(second.commerce?.offers?.monthly?.providers.stripe).toMatchObject({
      price_id: { test: "price_test", live: "price_live" },
    });
    expect(
      PricingEngine.fromDict(config).calculate({ operation: "export_report" }).total.toString(),
    ).toBe("2");
  });
  it("scopes scalar IDs without later reinterpreting them", async () => {
    const { resolveProviderId } = await import("../src/config/parse-commerce.js");
    const source = structuredClone(config);
    Object.assign(source.commerce.offers.monthly.providers.stripe, { price_id: "test_only" });
    const first = canonicalBursarConfigDict(source, "test");
    const second = canonicalBursarConfigDict(first, "live");
    expect(second.commerce?.offers?.monthly?.providers.stripe).toMatchObject({
      price_id: { test: "test_only" },
    });
    expect(() => resolveProviderId({ test: "test_only" }, "live")).toThrow(/live/);
  });
  it("checks duplicate provider IDs in all environments", () => {
    const source = structuredClone(config);
    source.commerce.offers.pack.providers.stripe.price_id.live = "price_live";
    expect(() => canonicalBursarConfigDict(source, "test")).toThrow(/duplicate provider/);
  });
  it("rejects scalar IDs that overlap an environment-specific binding", () => {
    const source = structuredClone(config);
    Object.assign(source.commerce.offers.monthly.providers.stripe, { price_id: "pack_live" });
    expect(() => canonicalBursarConfigDict(source)).toThrow(/duplicate provider/);
  });
});

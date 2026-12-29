import { Decimal } from "decimal.js";
import { describe, expect, it } from "vitest";

import type { BursarConfigData } from "../src/config.js";
import { PricingEngine } from "../src/engine.js";
import { ConfigError } from "../src/errors.js";
import { baseConfig } from "./helpers/config-fixture.js";

function mutableConfig(): BursarConfigData {
  return structuredClone(baseConfig());
}

function completionPricing(config: BursarConfigData) {
  return config.pricing!.rate_cards!.standard!.operations!.completion!;
}

describe("typed pricing engine", () => {
  it("rounds per-unit half-micro prices after multiplying before dividing", () => {
    const config = mutableConfig();
    completionPricing(config).rules = [];
    completionPricing(config).unmatched = {
      action: "charge",
      charge: { type: "per_unit", measure: "input_tokens", unit_size: "11", rate: "0.0000165" },
    };
    const engine = PricingEngine.fromDict(config);
    expect(
      engine
        .calculate({
          operation: "completion",
          measures: { input_tokens: 5 },
          dimensions: { model: "other" },
        })
        .total.toFixed(6),
    ).toBe("0.000008");
    expect(
      engine
        .calculate({
          operation: "completion",
          measures: { input_tokens: -0 },
          dimensions: { model: "other" },
        })
        .total.isZero(),
    ).toBe(true);
  });

  it("reports invalid decimal usage as a configuration error", () => {
    const engine = PricingEngine.fromDict(baseConfig());
    expect(() =>
      engine.calculate({
        operation: "completion",
        measures: { input_tokens: "bad" },
        dimensions: { model: "other" },
      }),
    ).toThrow(ConfigError);
  });

  it("isolates pricing and breakdown arithmetic from host Decimal settings", () => {
    const config = mutableConfig();
    completionPricing(config).rules = [];
    completionPricing(config).unmatched = {
      action: "charge",
      charge: {
        type: "per_unit",
        measure: "input_tokens",
        rate: "1.000000000000000000001",
      },
    };
    const engine = PricingEngine.fromDict(config);
    const input = new Decimal("99999999999999.999999");
    const precision = Decimal.precision;
    const rounding = Decimal.rounding;
    try {
      Decimal.set({ precision: 7, rounding: Decimal.ROUND_DOWN });
      const quote = engine.calculate({
        operation: "completion",
        measures: { input_tokens: input },
        dimensions: { model: "other" },
      });
      expect(quote.total.toFixed(6)).toBe("99999999999999.999999");
      expect(quote.total).toBeInstanceOf(Decimal);
    } finally {
      Decimal.set({ precision, rounding });
    }
  });

  it("preserves pricing inputs and outputs under host exponent limits", () => {
    const config = mutableConfig();
    completionPricing(config).rules = [];
    completionPricing(config).unmatched = {
      action: "charge",
      charge: { type: "per_unit", measure: "input_tokens", rate: "0.000001" },
    };
    const minE = Decimal.minE;
    const maxE = Decimal.maxE;
    try {
      Decimal.set({ minE: -2, maxE: 2 });
      const engine = PricingEngine.fromDict(config);
      const quote = engine.calculate({
        operation: "completion",
        measures: { input_tokens: 1 },
        dimensions: { model: "other" },
      });
      expect(quote.total.toFixed(6)).toBe("0.000001");
      expect(quote.total).toBeInstanceOf(Decimal);
    } finally {
      Decimal.set({ minE, maxE });
    }
  });

  it("isolates expression arithmetic from host precision and rounding", () => {
    const config = mutableConfig();
    completionPricing(config).rules = [];
    completionPricing(config).unmatched = {
      action: "charge",
      charge: {
        type: "expression",
        formula: "input_tokens * 0.00000049999999999999999999",
      },
    };
    const engine = PricingEngine.fromDict(config);
    const precision = Decimal.precision;
    const rounding = Decimal.rounding;
    try {
      Decimal.set({ precision: 3, rounding: Decimal.ROUND_UP });
      expect(
        engine
          .calculate({
            operation: "completion",
            measures: { input_tokens: new Decimal(1) },
            dimensions: { model: "other" },
          })
          .total.toFixed(6),
      ).toBe("0.000000");
    } finally {
      Decimal.set({ precision, rounding });
    }
  });

  it("avoids intermediate rounding across the six-place boundary", () => {
    const config = mutableConfig();
    completionPricing(config).rules = [];
    completionPricing(config).unmatched = {
      action: "charge",
      charge: {
        type: "per_unit",
        measure: "input_tokens",
        rate: "0.00000049999999999999999999",
      },
    };
    const engine = PricingEngine.fromDict(config);
    expect(
      engine
        .calculate({
          operation: "completion",
          measures: { input_tokens: 1 },
          dimensions: { model: "other" },
        })
        .total.toFixed(6),
    ).toBe("0.000000");
  });

  it("serializes its parsed configuration without re-validating camelCase fields", () => {
    const engine = PricingEngine.fromDict(baseConfig());
    const schema = engine.pricingSchema;
    expect(schema.version).toBe(1);
    expect(schema).toHaveProperty("pricing.rate_cards.standard");
    expect(schema).not.toHaveProperty("pricing.rateCards");
  });

  it("preserves sub-micro rates through canonical serialization", () => {
    const config = mutableConfig();
    completionPricing(config).rules = [];
    completionPricing(config).unmatched = {
      action: "charge",
      charge: { type: "per_unit", measure: "input_tokens", rate: "0.0000004" },
    };
    const engine = PricingEngine.fromDict(config);
    const reloaded = PricingEngine.fromDict(engine.pricingSchema);
    expect(
      reloaded
        .calculate({
          operation: "completion",
          measures: { input_tokens: 1000000 },
          dimensions: { model: "other" },
        })
        .total.toString(),
    ).toBe("0.4");
  });

  it("requires explicitly required measures while keeping optional measures sparse", () => {
    const config = mutableConfig();
    config.pricing!.operations.completion!.measures!.input_tokens!.required = true;
    const engine = PricingEngine.fromDict(config);
    expect(() =>
      engine.calculate({
        operation: "completion",
        dimensions: { model: "other" },
      }),
    ).toThrow(/requires usage measure 'input_tokens'/);
    expect(
      engine
        .calculate({
          operation: "completion",
          measures: { input_tokens: 0 },
          dimensions: { model: "other" },
        })
        .total.isZero(),
    ).toBe(true);
  });

  it("rejects invalid decimal charge rates and unit sizes", () => {
    const config = mutableConfig();
    completionPricing(config).unmatched = {
      action: "charge",
      charge: {
        type: "per_unit",
        measure: "input_tokens",
        rate: "-1",
        unit_size: "1",
      },
    };
    expect(() => PricingEngine.fromDict(config)).toThrow(/unmatched.charge.rate.*non-negative/);
    expect(() => PricingEngine.fromDict(config)).toThrow(
      "pricing.rate_cards.standard.operations.completion.unmatched.charge.rate must be a non-negative decimal",
    );
    completionPricing(config).unmatched = {
      action: "charge",
      charge: {
        type: "per_unit",
        measure: "input_tokens",
        rate: "0",
        unit_size: "0",
      },
    };
    expect(() => PricingEngine.fromDict(config)).toThrow(
      /unmatched.charge.unit_size.*greater than zero/,
    );
    try {
      PricingEngine.fromDict(config);
      throw new Error("expected configuration validation to fail");
    } catch (error) {
      expect(error).toBeInstanceOf(ConfigError);
      if (!(error instanceof ConfigError)) throw error;
      expect(error.message).not.toContain("unknown field");
      expect(error.validationErrors.length).toBeGreaterThan(1);
    }
  });

  it("rejects inherited names as unknown measures, dimensions, operations, and rate cards", () => {
    const engine = PricingEngine.fromDict(baseConfig());
    expect(() => engine.calculate({ operation: "constructor" })).toThrow(/unknown usage operation/);
    expect(() =>
      engine.calculate({
        operation: "completion",
        measures: { input_tokens: 1, constructor: 2 },
        dimensions: { model: "other" },
      }),
    ).toThrow(/undeclared measures constructor/);
    expect(() =>
      engine.calculate({
        operation: "completion",
        measures: { input_tokens: 1 },
        dimensions: { model: "other", constructor: "x" },
      }),
    ).toThrow(/undeclared dimensions constructor/);
    expect(() =>
      engine.calculate(
        {
          operation: "completion",
          measures: { input_tokens: 1 },
          dimensions: { model: "other" },
        },
        { rateCard: "constructor" },
      ),
    ).toThrow(/unknown rate card/);
  });

  it("handles an explicitly declared constructor measure", () => {
    const config = mutableConfig();
    Object.assign(config.pricing!.operations.completion!.measures!, {
      constructor: { unit: "token", required: false },
    });
    completionPricing(config).rules = [];
    completionPricing(config).unmatched = {
      action: "charge",
      charge: { type: "per_unit", measure: "constructor", rate: "2" },
    };
    const engine = PricingEngine.fromDict(config);
    expect(
      engine
        .calculate({
          operation: "completion",
          measures: { input_tokens: 1, constructor: 3 },
          dimensions: { model: "other" },
        })
        .total.toString(),
    ).toBe("6");
  });

  it("uses a matching typed rule", () => {
    const engine = PricingEngine.fromDict(baseConfig());
    const result = engine.calculate({
      operation: "completion",
      measures: { input_tokens: 2 },
      dimensions: { model: "gpt-fast" },
    });
    expect(result.total.eq(new Decimal("4.000000"))).toBe(true);
  });

  it("uses explicit unmatched charge", () => {
    const engine = PricingEngine.fromDict(baseConfig());
    const result = engine.calculate({
      operation: "completion",
      measures: { input_tokens: 2, output_tokens: 1 },
      dimensions: { model: "other" },
    });
    expect(result.total.eq(new Decimal("3.000000"))).toBe(true);
  });

  it("rejects unmatched dimensions when configured", () => {
    const config = mutableConfig();
    completionPricing(config).unmatched = {
      action: "reject",
    };
    const engine = PricingEngine.fromDict(config);
    expect(() =>
      engine.calculate({
        operation: "completion",
        measures: { input_tokens: 1 },
        dimensions: { model: "other" },
      }),
    ).toThrow(ConfigError);
  });

  it("calculates graduated pricing", () => {
    const config = mutableConfig();
    const completion = completionPricing(config);
    completion.rules = [];
    completion.unmatched = {
      action: "charge",
      charge: {
        type: "graduated",
        measure: "input_tokens",
        tiers: [
          { up_to: "10", rate: "1" },
          { up_to: null, rate: "2" },
        ],
      },
    };
    const engine = PricingEngine.fromDict(config);
    const result = engine.calculate({
      operation: "completion",
      measures: { input_tokens: 15 },
      dimensions: { model: "other" },
    });
    expect(result.total.toFixed(6)).toBe("20.000000");
  });

  it("rejects unknown operations, measures, and dimensions", () => {
    const pricing = PricingEngine.fromDict(baseConfig());
    expect(() => pricing.calculate({ operation: "missing", measures: {}, dimensions: {} })).toThrow(
      /unknown usage operation 'missing'/,
    );
    expect(() =>
      pricing.calculate({
        operation: "completion",
        measures: { surprise: 1 },
        dimensions: { model: "gpt-fast" },
      }),
    ).toThrow(/undeclared measures surprise/);
    expect(() =>
      pricing.calculate({
        operation: "completion",
        measures: { input_tokens: 1 },
        dimensions: { model: "gpt-fast", extra: "x" },
      }),
    ).toThrow(/undeclared dimensions extra/);
  });

  it("matches numeric dimensions independently of host exponent limits", () => {
    const config = mutableConfig();
    config.pricing!.operations.completion!.dimensions = {
      weight: { type: "number", required: true },
    };
    completionPricing(config).rules = [
      {
        when: { weight: { op: "eq", value: "0.000002" } },
        charge: { type: "flat", amount: "10" },
      },
    ];
    completionPricing(config).unmatched = {
      action: "charge",
      charge: { type: "flat", amount: "1" },
    };
    const minE = Decimal.minE;
    try {
      Decimal.set({ minE: -2 });
      const engine = PricingEngine.fromDict(config);
      expect(
        engine
          .calculate({
            operation: "completion",
            measures: { input_tokens: 1 },
            dimensions: { weight: "0.000001" },
          })
          .total.toString(),
      ).toBe("1");
      expect(
        engine
          .calculate({
            operation: "completion",
            measures: { input_tokens: 1 },
            dimensions: { weight: "0.000002" },
          })
          .total.toString(),
      ).toBe("10");
    } finally {
      Decimal.set({ minE });
    }
  });

  it("validates dimension types and required flags", () => {
    const config = mutableConfig();
    const configPricing = config.pricing;
    if (!configPricing) throw new Error("Expected pricing configuration");
    configPricing.operations.completion = {
      measures: {
        input_tokens: { unit: "token" },
        output_tokens: { unit: "token" },
      },
      dimensions: {
        model: { type: "string", required: false },
        premium: { type: "boolean", required: false },
        weight: { type: "number", required: true },
      },
    };
    const pricing = PricingEngine.fromDict(config);

    expect(() =>
      pricing.calculate({
        operation: "completion",
        measures: { input_tokens: 1 },
        dimensions: { model: 5, weight: 1 },
      }),
    ).toThrow(/dimension 'model' must be string/);
    expect(() =>
      pricing.calculate({
        operation: "completion",
        measures: { input_tokens: 1 },
        dimensions: { model: "gpt-fast", premium: "yes", weight: 1 },
      }),
    ).toThrow(/dimension 'premium' must be boolean/);
    expect(() =>
      pricing.calculate({
        operation: "completion",
        measures: { input_tokens: 1 },
        dimensions: { model: "gpt-fast", premium: true, weight: "Infinity" },
      }),
    ).toThrow(/dimension 'weight' must be finite/);
    expect(() =>
      pricing.calculate({
        operation: "completion",
        measures: { input_tokens: 1 },
        dimensions: { model: "gpt-fast", premium: true },
      }),
    ).toThrow(/requires dimension 'weight'/);
  });

  it("rejects negative measures", () => {
    const pricing = PricingEngine.fromDict(baseConfig());
    expect(() =>
      pricing.calculate({
        operation: "completion",
        measures: { input_tokens: -1 },
        dimensions: { model: "gpt-fast" },
      }),
    ).toThrow(/must be finite and non-negative/);
  });

  it("requires a rate card when more than one is configured", () => {
    const config = mutableConfig();
    config.pricing!.rate_cards!.enterprise = {
      extends: "standard",
      operations: {},
    };
    const pricing = PricingEngine.fromDict(config);
    expect(pricing.getRateCardForPlan(null)).toBeUndefined();
    expect(pricing.getRateCardForPlan("pro")).toBe("standard");
    expect(() =>
      pricing.calculate({
        operation: "completion",
        measures: { input_tokens: 1 },
        dimensions: { model: "gpt-fast" },
      }),
    ).toThrow(/rateCard is required/);
    expect(() =>
      pricing.calculate(
        {
          operation: "completion",
          measures: { input_tokens: 1 },
          dimensions: { model: "gpt-fast" },
        },
        { rateCard: "missing" },
      ),
    ).toThrow(/unknown rate card 'missing'/);
    const result = pricing.calculate(
      {
        operation: "completion",
        measures: { input_tokens: 1 },
        dimensions: { model: "gpt-fast" },
      },
      { rateCard: "enterprise" },
    );
    expect(result.total.eq(new Decimal("2.000000"))).toBe(true);
  });

  it("uses the nearest inherited charge and records the requested rate card", () => {
    const config = mutableConfig();
    const cards = config.pricing!.rate_cards!;
    cards.team = {
      extends: "standard",
      operations: {
        completion: {
          unmatched: { action: "charge", charge: { type: "flat", amount: "7" } },
        },
      },
    };
    cards.trial = { extends: "team", operations: {} };
    const result = PricingEngine.fromDict(config).calculate(
      { operation: "completion", dimensions: { model: "gpt-fast" }, measures: { input_tokens: 1 } },
      { rateCard: "trial" },
    );
    expect(result.total.toFixed(6)).toBe("7.000000");
    expect(result.breakdown.rateCard).toBe("trial");
  });

  it("fails when a rate card lacks the operation and cannot extend", () => {
    const config = mutableConfig();
    config.pricing!.rate_cards!.isolated = { operations: {} };
    const pricing = PricingEngine.fromDict(config);
    expect(() =>
      pricing.calculate(
        {
          operation: "completion",
          measures: { input_tokens: 1 },
          dimensions: { model: "gpt-fast" },
        },
        { rateCard: "isolated" },
      ),
    ).toThrow(/has no price for operation 'completion'/);
  });

  it("rejects a charge that evaluates negative", () => {
    const config = mutableConfig();
    const completion = completionPricing(config);
    completion.rules ??= [];
    completion.rules.push({
      when: { model: { op: "eq", value: "negative" } },
      charge: { type: "expression", formula: "input_tokens * -1" },
    });
    completion.unmatched = {
      action: "reject",
    };
    expect(() =>
      PricingEngine.fromDict(config).calculate({
        operation: "completion",
        measures: { input_tokens: 2 },
        dimensions: { model: "negative" },
      }),
    ).toThrow(/negative or non-finite credit cost/);
  });

  it("evaluates flat, package, volume, expression, and sum charges", () => {
    const config = mutableConfig();
    const completion = completionPricing(config);
    completion.rules = [
      {
        when: { model: { op: "eq", value: "flat" } },
        charge: { type: "flat", amount: "7.500000" },
      },
      {
        when: { model: { op: "eq", value: "package-ceil" } },
        charge: {
          type: "package",
          measure: "input_tokens",
          units: "10",
          amount: "2.000000",
          rounding: "ceil",
        },
      },
      {
        when: { model: { op: "eq", value: "package-floor" } },
        charge: {
          type: "package",
          measure: "input_tokens",
          units: "10",
          amount: "2.000000",
          rounding: "floor",
        },
      },
      {
        when: { model: { op: "eq", value: "package-nearest" } },
        charge: {
          type: "package",
          measure: "input_tokens",
          units: "10",
          amount: "2.000000",
          rounding: "nearest",
        },
      },
      {
        when: { model: { op: "eq", value: "volume" } },
        charge: {
          type: "volume",
          measure: "input_tokens",
          tiers: [
            { up_to: "10", rate: "1.000000" },
            { up_to: "50", rate: "2.000000" },
            { up_to: null, rate: "3.000000" },
          ],
        },
      },
      {
        when: { model: { op: "eq", value: "expression" } },
        charge: {
          type: "expression",
          formula: "input_tokens * 2 + output_tokens",
        },
      },
      {
        when: { model: { op: "eq", value: "sum" } },
        charge: {
          type: "sum",
          components: [
            { type: "flat", amount: "1.000000" },
            { type: "per_unit", measure: "input_tokens", rate: "0.500000" },
          ],
        },
      },
    ];
    completion.unmatched = { action: "reject" };
    const pricing = PricingEngine.fromDict(config);
    const calculate = (model: string, inputTokens: number, outputTokens = 0) =>
      pricing.calculate({
        operation: "completion",
        measures: { input_tokens: inputTokens, output_tokens: outputTokens },
        dimensions: { model },
      });

    expect(calculate("flat", 1).total.eq(new Decimal("7.500000"))).toBe(true);
    expect(calculate("package-ceil", 25).total.eq(new Decimal("6.000000"))).toBe(true);
    expect(calculate("package-floor", 25).total.eq(new Decimal("4.000000"))).toBe(true);
    expect(calculate("package-nearest", 25).total.eq(new Decimal("6.000000"))).toBe(true);
    expect(calculate("volume", 5).total.eq(new Decimal("5.000000"))).toBe(true);
    expect(calculate("volume", 15).total.eq(new Decimal("30.000000"))).toBe(true);
    expect(calculate("volume", 100).total.eq(new Decimal("300.000000"))).toBe(true);
    expect(calculate("expression", 3, 4).total.eq(new Decimal("10.000000"))).toBe(true);
    expect(calculate("sum", 2).total.eq(new Decimal("2.000000"))).toBe(true);
  });

  it("calculates batches and honors plan rate cards", () => {
    const pricing = PricingEngine.fromDict(baseConfig());
    const batch = pricing.calculateBatch(
      [
        {
          operation: "completion",
          measures: { input_tokens: 2 },
          dimensions: { model: "gpt-fast" },
        },
        {
          operation: "completion",
          measures: { input_tokens: 1 },
          dimensions: { model: "other" },
        },
      ],
      { rateCard: "standard" },
    );
    expect(batch).toHaveLength(2);
    expect(batch[0]!.total.eq(new Decimal("4.000000"))).toBe(true);
    expect(batch[1]!.total.eq(new Decimal("1.000000"))).toBe(true);
  });
});

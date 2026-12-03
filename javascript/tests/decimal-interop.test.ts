import { createRequire } from "node:module";
import { Decimal } from "decimal.js";
import { describe, expect, it, vi } from "vitest";
import { CreditsService } from "../src/credits/service.js";
import type { CreditStore } from "../src/credits/store.js";
import { PricingEngine } from "../src/engine.js";
import { evaluateExpression } from "../src/expr.js";
import type { BursarConfigData } from "../src/config.js";
import { baseConfig } from "./helpers/config-fixture.js";

const CommonJsDecimal: typeof Decimal = createRequire(import.meta.url)("decimal.js");

function testService(store: Partial<CreditStore>): CreditsService {
  // SAFETY: The fixture provides the sole store method exercised by addCredits.
  return new CreditsService(store as CreditStore);
}

describe("Decimal module interoperability", () => {
  it("accepts CJS, ESM, and cloned values at credit and pricing boundaries", async () => {
    expect(new CommonJsDecimal(1)).not.toBeInstanceOf(Decimal);
    const addCredits = vi.fn().mockResolvedValue({ amount: new Decimal("3.125") });
    const credits = testService({ addCredits });
    const config: BursarConfigData = baseConfig();
    config.pricing!.operations!.completion!.dimensions = { size: { type: "number" } };
    config.pricing!.rate_cards!.standard!.operations!.completion!.rules = [
      {
        when: { size: { op: "eq", value: "3.125" } },
        charge: { type: "per_unit", measure: "input_tokens", rate: "2" },
      },
    ];
    const engine = PricingEngine.fromDict(config);
    for (const Constructor of [Decimal, CommonJsDecimal, CommonJsDecimal.clone()]) {
      const value = new Constructor("3.125");
      await credits.addCredits("user", value, { idempotencyKey: "interop" });
      expect(addCredits.mock.calls.at(-1)?.[1].toString()).toBe("3.125");
      expect(evaluateExpression("x * 2", { x: value }).toString()).toBe("6.25");
      const result = engine.calculate({
        operation: "completion",
        measures: { input_tokens: value },
        dimensions: { size: value },
      });
      expect(result.total.toString()).toBe("6.25");
      expect(result.breakdown).toMatchObject({ dimensions: { size: "3.125" } });
    }
  });

  it("rejects malformed objects pretending to be Decimal", async () => {
    const addCredits = vi.fn();
    const credits = testService({ addCredits });
    const fake = { toStringTag: "[object Decimal]", s: 1, e: 0, d: ["invalid"] };
    // SAFETY: Invalid JavaScript input tests the runtime boundary.
    await expect(
      credits.addCredits("user", fake as never, { idempotencyKey: "fake" }),
    ).rejects.toThrow();
    expect(addCredits).not.toHaveBeenCalled();
    // SAFETY: Invalid JavaScript input tests the runtime boundary.
    expect(() => evaluateExpression("x", { x: fake as never })).toThrow();
  });

  it("preserves external values after their constructor's precision and exponent limits change", () => {
    const value = new CommonJsDecimal("0.000001234567890123456789");
    const precision = CommonJsDecimal.precision;
    const minE = CommonJsDecimal.minE;
    try {
      CommonJsDecimal.set({ precision: 4, minE: -2 });
      expect(evaluateExpression("x * 2", { x: value }).toString()).toBe(
        "0.000002469135780246913578",
      );
    } finally {
      CommonJsDecimal.set({ precision, minE });
    }
  });
});

import { describe, it, expect } from "vitest";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";
import { Decimal } from "decimal.js";
import { z } from "zod";
import {
  evaluateExpression,
  validateExpression as validateSdkExpression,
  quantizeMoney,
} from "../src/expr.js";
import { ExpressionError } from "../src/errors.js";

const TEST_VARIABLES = new Set(["input_tokens", "output_tokens", "tool_calls", "x"]);

function validateExpression(
  expression: string,
  knownVariables: Iterable<string> = TEST_VARIABLES,
): void {
  validateSdkExpression(expression, knownVariables);
}

// Helper: evaluate then quantize to a 6dp string, like the engine cost boundary.
function evalStr(expr: string, vars: Record<string, number>): string {
  return quantizeMoney(evaluateExpression(expr, vars)).toFixed(6);
}

describe("validateExpression", () => {
  it("accepts simple arithmetic", () => {
    expect(() => validateExpression("input_tokens * 2 + output_tokens")).not.toThrow();
  });

  it("accepts expressions with allowed functions", () => {
    expect(() => validateExpression("ceil(input_tokens * 0.001)")).not.toThrow();
    expect(() => validateExpression("floor(output_tokens / 1000)")).not.toThrow();
    expect(() => validateExpression("min(input_tokens, output_tokens) * 0.5")).not.toThrow();
    expect(() => validateExpression("max(0, tool_calls - 5) * 2")).not.toThrow();
    expect(() => validateExpression("round(input_tokens * 0.001)")).not.toThrow();
  });

  it("accepts ternary expressions (X if cond else Y)", () => {
    expect(() =>
      validateExpression("output_tokens * 0.5 if output_tokens > 1000 else output_tokens * 0.3"),
    ).not.toThrow();
  });

  it("accepts boolean operators", () => {
    expect(() =>
      validateExpression("5 if (tool_calls > 0 and tool_calls <= 10) else 10"),
    ).not.toThrow();
  });

  it("rejects disallowed function", () => {
    expect(() => validateExpression("abs(input_tokens)")).toThrow(ExpressionError);
  });

  it("rejects expression with no variables", () => {
    expect(() => validateExpression("42")).toThrow(ExpressionError);
    expect(() => validateExpression("2 + 2")).toThrow(ExpressionError);
  });

  it("accepts if function call", () => {
    expect(() =>
      validateExpression("if(input_tokens > 1000, input_tokens * 0.5, input_tokens * 0.3)"),
    ).not.toThrow();
  });

  it("accepts tier function", () => {
    // 8 args = 3 (threshold, rate) pairs + default (even, >= 4) — valid.
    expect(() => validateExpression("tier(tool_calls, 0, 0, 10, 5, 100, 10, 20)")).not.toThrow();
  });

  it("accepts clamp function", () => {
    expect(() => validateExpression("clamp(tool_calls, 0, 100)")).not.toThrow();
  });

  it("accepts not prefix in comparison", () => {
    expect(() => validateExpression("5 if not (tool_calls > 10) else 10")).not.toThrow();
  });

  it("accepts standalone not prefix", () => {
    expect(() => validateExpression("not (tool_calls > 10)")).not.toThrow();
  });

  it("rejects syntax errors", () => {
    // CHANGED: "input_tokens **" now rejects because ** is disallowed entirely
    // (previously this only failed for being a dangling operator).
    expect(() => validateExpression("input_tokens **")).toThrow(ExpressionError);
    expect(() => validateExpression("input_tokens +")).toThrow(ExpressionError);
  });

  // ── M5: variable-name validation against a known metric set ──
  it("rejects unknown variable when a known set is provided", () => {
    const known = new Set(["input_tokens", "output_tokens"]);
    expect(() => validateExpression("inputtokens * 0.001", known)).toThrow(ExpressionError);
  });

  it("accepts known variables when a known set is provided", () => {
    const known = new Set(["input_tokens", "output_tokens"]);
    expect(() => validateExpression("input_tokens * 0.001", known)).not.toThrow();
  });

  // ── C5/C7: exponentiation rejected at validate time ──
  it("rejects ** (exponentiation) entirely", () => {
    expect(() => validateExpression("input_tokens ** 2")).toThrow(ExpressionError);
    expect(() => validateExpression("2 ** input_tokens")).toThrow(ExpressionError);
    expect(() => validateExpression("input_tokens ** 9 ** 9")).toThrow(ExpressionError);
  });

  // ── H11: malformed number literals rejected ──
  it("rejects malformed number literals (1.2.3)", () => {
    expect(() => validateExpression("input_tokens * 1.2.3")).toThrow(ExpressionError);
  });
});

describe("evaluateExpression (Decimal results)", () => {
  it("evaluates simple arithmetic as Decimal", () => {
    const r = evaluateExpression("input_tokens * 2", { input_tokens: 100 });
    expect(r).toBeInstanceOf(Decimal);
    expect(r.toString()).toBe("200");
  });

  it("evaluates min function", () => {
    expect(
      evaluateExpression("min(input_tokens, output_tokens) * 0.5", {
        input_tokens: 100,
        output_tokens: 200,
      }).toString(),
    ).toBe("50");
  });

  it("evaluates max function", () => {
    expect(evaluateExpression("max(0, tool_calls - 5)", { tool_calls: 10 }).toString()).toBe("5");
  });

  it("evaluates round(x, ndigits) half-up", () => {
    expect(
      evaluateExpression("round(input_tokens * 0.001, 1)", { input_tokens: 1250 }).toString(),
    ).toBe("1.3");
  });

  it("evaluates ternary (greater than)", () => {
    expect(
      evaluateExpression("output_tokens * 0.5 if output_tokens > 1000 else output_tokens * 0.3", {
        output_tokens: 2000,
      }).toString(),
    ).toBe("1000");
    expect(
      evaluateExpression("output_tokens * 0.5 if output_tokens > 1000 else output_tokens * 0.3", {
        output_tokens: 500,
      }).toString(),
    ).toBe("150");
  });

  it("evaluates comparisons", () => {
    expect(
      evaluateExpression("0 if tool_calls == 0 else tool_calls * 2", { tool_calls: 0 }).toString(),
    ).toBe("0");
    expect(
      evaluateExpression("0 if tool_calls == 0 else tool_calls * 2", { tool_calls: 5 }).toString(),
    ).toBe("10");
  });

  it("evaluates boolean and", () => {
    expect(
      evaluateExpression("5 if (tool_calls > 0 and tool_calls <= 10) else 10", {
        tool_calls: 5,
      }).toString(),
    ).toBe("5");
    expect(
      evaluateExpression("5 if (tool_calls > 0 and tool_calls <= 10) else 10", {
        tool_calls: 15,
      }).toString(),
    ).toBe("10");
  });

  it("evaluates boolean or", () => {
    expect(
      evaluateExpression("20 if (tool_calls > 10 or input_tokens > 1000) else 10", {
        tool_calls: 5,
        input_tokens: 2000,
      }).toString(),
    ).toBe("20");
  });

  it("handles modulo", () => {
    expect(evaluateExpression("input_tokens % 3", { input_tokens: 10 }).toString()).toBe("1");
  });

  it("treats bare built-in names as variables", () => {
    expect(() => validateExpression("min + 1", ["min"])).not.toThrow();
    expect(evaluateExpression("min + max(min, 2)", { min: 3 }).toString()).toBe("6");
    expect(() => evaluateExpression("min + x", { x: 1 })).toThrow(/undefined variable.*min/);
  });

  it("evaluates if() function — truthy condition returns then branch", () => {
    expect(
      evaluateExpression("if(tool_calls > 10, tool_calls * 5, tool_calls * 2)", {
        tool_calls: 20,
      }).toString(),
    ).toBe("100");
  });

  it("evaluates if() function — falsy condition returns else branch", () => {
    expect(
      evaluateExpression("if(tool_calls > 10, tool_calls * 5, tool_calls * 2)", {
        tool_calls: 5,
      }).toString(),
    ).toBe("10");
  });

  it("evaluates not prefix", () => {
    expect(
      evaluateExpression("5 if not (tool_calls > 10) else 10", { tool_calls: 5 }).toString(),
    ).toBe("5");
    expect(
      evaluateExpression("5 if not (tool_calls > 10) else 10", { tool_calls: 15 }).toString(),
    ).toBe("10");
  });

  it("validates percentile function", () => {
    expect(() => validateExpression("percentile(50, input_tokens, output_tokens)")).not.toThrow();
  });

  it("evaluates double negation", () => {
    expect(
      evaluateExpression("0 if not not (tool_calls > 0) else 5", { tool_calls: 10 }).toString(),
    ).toBe("0");
    expect(
      evaluateExpression("0 if not not (tool_calls > 0) else 5", { tool_calls: 0 }).toString(),
    ).toBe("5");
  });
});

// ── Decimal precision and deterministic money behavior ──
describe("Decimal precision & money safety", () => {
  it("parses numeric literals exactly from string form", () => {
    expect(evaluateExpression("input_tokens * 0.07", { input_tokens: 3 }).toString()).toBe("0.21");
  });
});

// ── Expression sandbox safety ──
describe("sandbox safety", () => {
  const escapes: Array<[string, Record<string, number>]> = [
    ["prototype + input_tokens", { input_tokens: 1 }],
    ["toString + input_tokens", { input_tokens: 1 }],
    ["hasOwnProperty + input_tokens", { input_tokens: 1 }],
    ["valueOf + input_tokens", { input_tokens: 1 }],
  ];
  it.each(escapes)("rejects prototype-chain identifier in %s", (expr, vars) => {
    // C6: own-property check rejects inherited members as undefined variables.
    expect(() => evaluateExpression(expr, vars)).toThrow(ExpressionError);
  });

  it("rejects attribute access (input_tokens.__class__)", () => {
    expect(() => validateExpression("input_tokens.__class__")).toThrow(ExpressionError);
  });
});

// ── Helper arity and range validation ──
describe("helper arity & range validation", () => {
  it("clamp requires exactly 3 args", () => {
    expect(() => validateExpression("clamp(input_tokens)")).toThrow(ExpressionError);
    expect(() => validateExpression("clamp(input_tokens, 0)")).toThrow(ExpressionError);
    expect(() => validateExpression("clamp(input_tokens, 0, 1, 2)")).toThrow(ExpressionError);
  });

  it("if requires exactly 3 args", () => {
    expect(() => validateExpression("if(input_tokens > 0, 5)")).toThrow(ExpressionError);
    expect(() => validateExpression("if(input_tokens > 0, 5, 1, 2)")).toThrow(ExpressionError);
  });

  it("tier requires an even arg count >= 4 (value + N>=1 pairs + default)", () => {
    // The signature is a value, one or more (threshold, rate) pairs, and a
    // trailing default. Therefore valid calls have an even argument count.
    expect(() => validateExpression("tier(input_tokens, 100, 1, 9)")).not.toThrow(); // 4 args ok (1 pair + default)
    expect(() => validateExpression("tier(input_tokens, 100, 1, 500, 2, 3)")).not.toThrow(); // 6 args ok (2 pairs + default)
    expect(() => validateExpression("tier(input_tokens)")).toThrow(ExpressionError); // 1 arg
    expect(() => validateExpression("tier(input_tokens, 100)")).toThrow(ExpressionError); // 2 args
    expect(() => validateExpression("tier(input_tokens, 100, 1)")).toThrow(ExpressionError); // 3 args (odd)
    expect(() => validateExpression("tier(input_tokens, 0, 0, 10, 5)")).toThrow(ExpressionError); // 5 args (odd)
    expect(() => validateExpression("tier(input_tokens, 1, 2, 3, 4, 5, 6)")).toThrow(
      ExpressionError,
    ); // 7 args (odd)
  });

  it("percentile requires >= 2 args and p in 0..100", () => {
    expect(() => validateExpression("percentile(50)")).toThrow(ExpressionError);
    expect(() => evaluateExpression("percentile(-1, 1, 2, 3)", { input_tokens: 1 })).toThrow(
      ExpressionError,
    );
  });

  it("min/max require >= 1 arg", () => {
    expect(() => validateExpression("min()")).toThrow(ExpressionError);
    expect(() => validateExpression("max()")).toThrow(ExpressionError);
  });
});

// ── E7: round(x, n) with ndigits ──
describe("round(x, n) with ndigits argument", () => {
  it("rounds negative and fractional digit counts like Python", () => {
    expect(evaluateExpression("round(input_tokens, -1)", { input_tokens: 15 }).toString()).toBe(
      "20",
    );
    expect(evaluateExpression("round(input_tokens, -1.9)", { input_tokens: 15 }).toString()).toBe(
      "20",
    );
    expect(evaluateExpression("round(input_tokens, 1.9)", { input_tokens: 1.25 }).toString()).toBe(
      "1.3",
    );
  });
  it("round(1.23456, 2) returns 1.23 (ROUND_HALF_UP)", () => {
    // round is supported with 2 args: toDecimalPlaces(2, ROUND_HALF_UP)
    expect(
      evalStr("round(input_tokens, output_tokens)", { input_tokens: 1.23456, output_tokens: 2 }),
    ).toBe("1.230000");
  });

  it("round(1.235, 2) rounds half-up to 1.24", () => {
    expect(
      evalStr("round(input_tokens, output_tokens)", { input_tokens: 1.235, output_tokens: 2 }),
    ).toBe("1.240000");
  });
});

describe("decimal literals", () => {
  it("accepts either side of a decimal point with a digit", () => {
    expect(evalStr("input_tokens * 1.", { input_tokens: 5 })).toBe("5.000000");
    expect(evalStr("input_tokens * .2", { input_tokens: 5 })).toBe("1.000000");
  });

  it("rejects an incomplete exponent", () => {
    expect(() => evaluateExpression("input_tokens * 1e", { input_tokens: 5 })).toThrow(
      ExpressionError,
    );
  });
});

// ── Cross-SDK parity fixture ──
// Python, Go, and JavaScript share the same expected amounts and errors.
const __dirname = dirname(fileURLToPath(import.meta.url));
const fixturePath = resolve(__dirname, "../../tests/parity/expression_cases.json");
const exprCaseSchema = z.object({
  name: z.string(),
  expr: z.string(),
  vars: z.record(z.string(), z.number()),
  expected: z.string().optional(),
  expect_error: z.boolean().optional(),
});
const fixture = z
  .object({ expression_cases: z.array(exprCaseSchema) })
  .parse(JSON.parse(readFileSync(fixturePath, "utf8")));

describe("parity fixture — expression_cases", () => {
  for (const c of fixture.expression_cases) {
    it(c.name, () => {
      if (c.expect_error) {
        expect(() => evaluateExpression(c.expr, c.vars)).toThrow(ExpressionError);
      } else {
        const result = quantizeMoney(evaluateExpression(c.expr, c.vars)).toFixed(6);
        expect(result).toBe(c.expected);
      }
    });
  }
});

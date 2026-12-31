import { describe, expect, it } from "vitest";
import { creditsToMajorUnits, minorToMajorUnits } from "../src/browser.js";

describe("display conversions", () => {
  it("converts signed credits with the configured scale", () => {
    expect(creditsToMajorUnits("1230", "1000")).toBe("1.23");
    expect(creditsToMajorUnits("-500", "1000")).toBe("-0.5");
    expect(creditsToMajorUnits("0.000001", "1000")).toBe("1e-9");
    expect(creditsToMajorUnits("9007199254740991", "1000")).toBe("9007199254740.991");
    for (const value of ["invalid", "NaN", "Infinity"]) {
      expect(() => creditsToMajorUnits(value, "1000")).toThrow(RangeError);
      expect(() => creditsToMajorUnits("1", value)).toThrow(RangeError);
    }
    for (const scale of ["0", "-1"])
      expect(() => creditsToMajorUnits("1", scale)).toThrow(RangeError);
  });

  it("uses currency minor-unit precision and preserves exact integer amounts", () => {
    expect(minorToMajorUnits(123, "USD")).toBe("1.23");
    expect(minorToMajorUnits(123, "JPY")).toBe("123");
    expect(minorToMajorUnits(123, "KWD")).toBe("0.123");
    expect(minorToMajorUnits(-1, "USD")).toBe("-0.01");
    expect(minorToMajorUnits(Number.MAX_SAFE_INTEGER, "USD")).toBe("90071992547409.91");
    for (const amount of [NaN, Infinity, 1.1, Number.MAX_SAFE_INTEGER + 1]) {
      expect(() => minorToMajorUnits(amount, "USD")).toThrow(RangeError);
    }
    expect(() => minorToMajorUnits(1, "US")).toThrow(RangeError);
  });
});

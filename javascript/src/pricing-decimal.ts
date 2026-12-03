import { Decimal } from "decimal.js";

// Isolate pricing from applications that configure decimal.js globally. Fifty
// significant digits provide 30 guard digits beyond the database's 20-digit
// credit amounts; final credit amounts are rounded to six decimal places.
export const PricingDecimal = Decimal.clone({
  defaults: true,
  precision: 50,
  rounding: Decimal.ROUND_HALF_UP,
});

function isNativeDecimal(value: Decimal): boolean {
  return value instanceof Decimal;
}

/** Accept decimal.js instances from its CJS, ESM, and cloned constructors. */
// Runtime inputs must be validated before they can be narrowed to Decimal.
// oxlint-disable-next-line anti-slop/no-unknown-parameters
export function isDecimalValue(value: unknown): value is Decimal {
  if (!Decimal.isDecimal(value)) return false;
  if (isNativeDecimal(value)) return true;
  const prototype = Object.getPrototypeOf(value);
  if (!prototype || prototype === Object.prototype || typeof value.toExponential !== "function")
    return false;
  try {
    // Decimal.isDecimal uses a public marker, so also require an actual
    // decimal.js operation to produce a parseable canonical representation.
    new PricingDecimal(value.toExponential());
    return true;
  } catch {
    return false;
  }
}

/** Copy even existing Decimal instances so arithmetic uses the pricing context. */
export function pricingDecimal(value: Decimal.Value): Decimal {
  if (Decimal.isDecimal(value) && !isNativeDecimal(value)) {
    if (!isDecimalValue(value)) throw new TypeError("Invalid Decimal value");
    return new PricingDecimal(value.toExponential());
  }
  return new PricingDecimal(value);
}

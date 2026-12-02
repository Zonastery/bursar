import { Decimal } from "decimal.js";

// Isolate pricing from applications that configure decimal.js globally. Fifty
// significant digits provide 30 guard digits beyond the database's 20-digit
// credit amounts; final credit amounts are rounded to six decimal places.
export const PricingDecimal = Decimal.clone({
  defaults: true,
  precision: 50,
  rounding: Decimal.ROUND_HALF_UP,
});

/** Copy even existing Decimal instances so arithmetic uses the pricing context. */
export function pricingDecimal(value: Decimal.Value): Decimal {
  return new PricingDecimal(value);
}

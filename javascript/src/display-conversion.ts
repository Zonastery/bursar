import Decimal from "decimal.js";

/** Convert signed credits to major currency units using the catalog display scale. */
export function creditsToMajorUnits(credits: Decimal.Value, unitsPerMajor: Decimal.Value): string {
  let amount: Decimal;
  let scale: Decimal;
  try {
    amount = new Decimal(credits);
    scale = new Decimal(unitsPerMajor);
  } catch {
    throw new RangeError("credits and units per major must be finite numbers");
  }
  if (!amount.isFinite() || !scale.isFinite() || scale.lte(0))
    throw new RangeError("credits must be finite and units per major must be positive and finite");
  return amount.div(scale).toString();
}

/** Convert an integer minor-unit amount to a decimal string using currency precision. */
export function minorToMajorUnits(amountMinor: number, currency: string): string {
  if (!Number.isSafeInteger(amountMinor))
    throw new RangeError("minor amount must be a safe integer");
  if (!/^[A-Za-z]{3}$/.test(currency)) throw new RangeError("currency must be a three-letter code");
  const precision =
    new Intl.NumberFormat("en", { style: "currency", currency }).resolvedOptions()
      .maximumFractionDigits ?? 2;
  return new Decimal(amountMinor).div(new Decimal(10).pow(precision)).toFixed(precision);
}

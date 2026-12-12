import { Decimal } from "decimal.js";
import { isDecimalValue, pricingDecimal } from "../pricing-decimal.js";

import type { ExactAmount, MetricsOrAmount } from "./service-types.js";

/** Parse an exact public credit amount without accepting IEEE-754 numbers. */
export function toDecimal(value: ExactAmount): Decimal {
  let amount: Decimal;
  if (isDecimalValue(value)) {
    amount = pricingDecimal(value);
  } else if (typeof value === "string" && value.length > 0) {
    try {
      amount = pricingDecimal(value);
    } catch (cause) {
      throw new TypeError("amount must be a valid decimal string", { cause });
    }
  } else {
    throw new TypeError("amount must be a Decimal or decimal string");
  }
  if (!amount.isFinite()) throw new RangeError("amount must be finite");
  return amount;
}

export function isAmount(value: MetricsOrAmount): value is ExactAmount {
  return typeof value === "string" || isDecimalValue(value);
}

/** Enforce the exact-money contract for untyped JavaScript callers. */
export function rejectNativeCreditAmount(value: MetricsOrAmount): void {
  if (typeof value === "number") {
    throw new TypeError("amount must be a Decimal or decimal string");
  }
}

import type { Decimal } from "decimal.js";
import type { StructuredObject } from "./shared/json.js";

/** Quantized credit total and pricing evidence for a usage event. */
export interface CostBreakdown {
  total: Decimal;
  breakdown: StructuredObject;
}

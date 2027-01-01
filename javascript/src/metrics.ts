import type { Decimal } from "decimal.js";

/** One provider-neutral billable operation. */
export interface UsageMetrics {
  operation: string;
  measures?: Record<string, number | string | Decimal>;
  dimensions?: Record<string, string | number | boolean | Decimal.Value>;
}

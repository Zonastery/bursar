import { Decimal } from "decimal.js";
import { z } from "zod";
import { pricingDecimal } from "../pricing-decimal.js";
import type { CreditMetadata } from "./types/index.js";

// PostgreSQL rejects metadata objects over 16 KiB. Check the expanded decimal
// length before formatting so a huge exponent cannot allocate an unbounded string.
export function ratedDecimalText(value: Decimal.Value): string {
  const amount = pricingDecimal(value);
  if (!amount.isFinite()) throw new RangeError("usage decimal must be finite");
  if (amount.isZero()) return "0";
  const places = amount.decimalPlaces();
  const length =
    Math.max(amount.e + 1, 1) + (places > 0 ? places + 1 : 0) + (amount.isNegative() ? 1 : 0);
  if (length > 16384) throw new RangeError("usage decimal exceeds 16 KiB");
  return amount.toFixed();
}

export function ratedMeasures(values: Record<string, Decimal.Value> = {}): Record<string, string> {
  return Object.fromEntries(
    Object.entries(values).map(([key, value]) => [key, ratedDecimalText(value)]),
  );
}

export function ratedDimensions(
  values: Record<string, string | boolean | Decimal.Value> = {},
): Record<string, string | boolean> {
  return Object.fromEntries(
    Object.entries(values).map(([key, value]) => [
      key,
      typeof value === "string" || typeof value === "boolean" ? value : ratedDecimalText(value),
    ]),
  );
}

const systemKeys = new Set([
  "operation",
  "measures",
  "dimensions",
  "breakdownTotal",
  "breakdown_total",
  "idempotencyKey",
  "idempotency_key",
]);

const metadataSchema = z.object({
  providerRequestId: z
    .string()
    .refine((value) => Array.from(value).length <= 512)
    .optional(),
  referenceType: z.string().optional(),
  referenceId: z.string().optional(),
  traceId: z
    .string()
    .regex(/^[0-9a-f]{32}$/)
    .optional(),
  spanId: z
    .string()
    .regex(/^[0-9a-f]{16}$/)
    .optional(),
});

export function callerMetadata(
  values: CreditMetadata | null | undefined,
  rated = false,
): CreditMetadata {
  const result: CreditMetadata = Object.fromEntries(
    Object.entries(values ?? {}).filter(
      ([key, value]) =>
        value != null &&
        key !== "idempotency_key" &&
        key !== "idempotencyKey" &&
        (!rated || !systemKeys.has(key)),
    ),
  );
  for (const [snake, camel] of [
    ["provider_request_id", "providerRequestId"],
    ["reference_type", "referenceType"],
    ["reference_id", "referenceId"],
    ["trace_id", "traceId"],
    ["span_id", "spanId"],
  ] as const) {
    if (result[snake] != null && result[camel] != null && result[snake] !== result[camel])
      throw new TypeError(`Conflicting metadata fields: ${snake} and ${camel}`);
    if (result[camel] == null && result[snake] != null)
      Object.assign(result, { [camel]: result[snake] });
    delete result[snake];
  }
  metadataSchema.parse(result);
  return result;
}

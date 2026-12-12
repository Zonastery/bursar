import { Decimal } from "decimal.js";
import { PricingDecimal } from "../../../pricing-decimal.js";
import { z } from "zod";

export const PositiveDecimalSchema = z
  .union([z.string(), z.number(), z.instanceof(Decimal)])
  .transform((value) => new PricingDecimal(value))
  .refine((value) => value.isFinite() && value.gt(0), "expected a finite positive decimal");

export const SafeMinorUnitsSchema = z
  .union([z.string().regex(/^\d+$/), z.number().int().nonnegative().safe()])
  .transform(Number)
  .refine(Number.isSafeInteger, "minor-unit amount exceeds JavaScript's safe integer range");

export const BillingTimestamp = z
  .union([z.string().datetime({ offset: true }), z.date()])
  .transform((value) => (value instanceof Date ? value.toISOString() : value));

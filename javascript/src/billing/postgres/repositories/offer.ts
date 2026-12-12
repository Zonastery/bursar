import { PricingDecimal } from "../../../pricing-decimal.js";
import { Decimal } from "decimal.js";
import { z } from "zod";
import { StoreError } from "../../../errors.js";
import type { QueryFn } from "../../../shared/postgres-types.js";
import { postgresUuid, safeParse, unwrapJsonb } from "../../../shared/postgres-validation.js";

const PositiveDecimalSchema = z
  .union([z.string(), z.number(), z.instanceof(Decimal)])
  .transform((value) => new PricingDecimal(value))
  .refine((value) => value.isFinite() && value.gt(0), "expected a finite positive decimal");

const CatalogOfferRowSchema = z
  .object({
    id: postgresUuid,
    plan_id: postgresUuid,
    catalog_revision_id: postgresUuid,
    offer_key: z.string().min(1),
    plan_key: z.string().min(1),
    billing_unit: z.enum(["day", "week", "month", "year"]),
    billing_count: z.number().int().positive(),
    cycle_grant_amount: PositiveDecimalSchema.nullable(),
    cycle_grant_bucket_key: z.string().min(1).nullable(),
    cycle_grant_renewal: z.enum(["replace_previous", "accumulate"]).nullable(),
  })
  .strict()
  .superRefine((row, ctx) => {
    const grantFields = [
      row.cycle_grant_amount,
      row.cycle_grant_bucket_key,
      row.cycle_grant_renewal,
    ];
    if (
      grantFields.some((value) => value !== null) &&
      grantFields.some((value) => value === null)
    ) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: "cycle grant fields must either all be set or all be null",
      });
    }
  });

interface BillingOfferRowBase {
  id: string;
  planId: string;
  offerKey: string;
  plan: string;
  interval: "day" | "week" | "month" | "year";
  intervalCount: number;
}

export type BillingOfferRow = BillingOfferRowBase &
  (
    | {
        grantCredits: null;
        grantBucket: null;
        grantReplacePrior: false;
      }
    | {
        grantCredits: Decimal;
        grantBucket: string;
        grantReplacePrior: boolean;
      }
  );

/** Repository for billing offer resolution. */
export class BillingOfferRepository {
  constructor(private readonly query: QueryFn) {}

  async resolveByPrice(
    provider: string,
    priceId: string | null,
    productId: string | null,
    checkout?: { accountId: string; intentId: string; lookupKey?: string | null },
  ): Promise<BillingOfferRow | null> {
    const lookupType =
      priceId !== null ? "price_id" : productId !== null ? "product_id" : "subscription";
    return this.resolve(
      provider,
      lookupType,
      priceId ?? productId ?? checkout?.lookupKey ?? null,
      "resolveByPrice",
      checkout,
    );
  }

  async resolveByLookup(provider: string, lookupKey: string): Promise<BillingOfferRow | null> {
    return this.resolve(provider, "subscription", lookupKey, "resolveByLookup");
  }

  private async resolve(
    provider: string,
    lookupType: "price_id" | "product_id" | "subscription",
    lookupValue: string | null,
    operation: string,
    checkout?: { accountId: string; intentId: string; lookupKey?: string | null },
  ): Promise<BillingOfferRow | null> {
    if (!provider.trim()) throw new TypeError("provider must not be empty");
    if (!lookupValue?.trim()) return null;

    const context = `BillingOfferRepository.${operation}`;
    const rows = await this.query(
      "SELECT * FROM bursar.resolve_catalog_offer($1, $2, $3, $4::uuid, $5::uuid)",
      [provider, lookupType, lookupValue, checkout?.accountId ?? null, checkout?.intentId ?? null],
    );
    if (rows.length > 1) {
      throw new StoreError(`${context}: expected at most one offer`, {
        details: { rowCount: rows.length },
      });
    }
    const raw = unwrapJsonb(rows);
    if (raw?.id == null) return null;
    const offer = safeParse(CatalogOfferRowSchema, raw, context);
    const resolvedOffer: BillingOfferRowBase = {
      id: offer.id,
      planId: offer.plan_id,
      offerKey: offer.offer_key,
      plan: offer.plan_key,
      interval: offer.billing_unit,
      intervalCount: offer.billing_count,
    };
    if (offer.cycle_grant_amount === null) {
      return {
        ...resolvedOffer,
        grantCredits: null,
        grantBucket: null,
        grantReplacePrior: false,
      };
    }
    if (offer.cycle_grant_bucket_key === null || offer.cycle_grant_renewal === null) {
      throw new StoreError(`${context}: resolved offer has an incomplete cycle grant`, {
        details: { offerId: offer.id, catalogRevisionId: offer.catalog_revision_id },
      });
    }
    return {
      ...resolvedOffer,
      grantCredits: offer.cycle_grant_amount,
      grantBucket: offer.cycle_grant_bucket_key,
      grantReplacePrior: offer.cycle_grant_renewal === "replace_previous",
    };
  }
}

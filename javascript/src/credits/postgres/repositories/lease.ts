import { PricingDecimal } from "../../../pricing-decimal.js";
import { z } from "zod";
import type { CallProc } from "../../../shared/postgres-types.js";
import { ChargeReceiptSchema, deductionRow, type DeductionRow } from "./deduction.js";
import {
  optionalRecordRow,
  postgresUuid,
  requireRow,
  safeParse,
} from "../../../shared/postgres-validation.js";
import { StoreError } from "../../../errors.js";
import { quantizeMoney } from "../../../expr.js";
import { decimalValue } from "../value-mappers.js";

const decimal = z.union([z.string().min(1), z.number().finite()] as const);
const timestamp = z.union([z.string().min(1), z.date()] as const).transform((value, context) => {
  const parsed = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    context.addIssue({
      code: "custom",
      message: "expected a valid timestamp",
    });
    return z.NEVER;
  }
  return parsed.toISOString();
});
const safeInteger = z
  .union([z.number().int(), z.string().regex(/^\d+$/)] as const)
  .transform(Number)
  .refine(Number.isSafeInteger, "expected a safe integer");
const leaseStatus = z.enum(["active", "settling", "settled", "released", "expired"]);

// Acquisition may replay a terminal lease. Such a receipt must not authorize work.
const LeaseAcquireRpcRowSchema = z
  .object({
    lease_id: postgresUuid.nullable(),
    status: leaseStatus,
    reserved_amount: decimal,
    expires_at: timestamp.nullable(),
    minimum_balance: decimal.nullable(),
    available: decimal.nullable(),
    reserved_total: decimal.nullable(),
    error_code: z.string().min(1).nullable(),
  })
  .strict()
  .superRefine((row, context) => {
    if (
      row.error_code === null &&
      (row.lease_id === null ||
        row.expires_at === null ||
        row.minimum_balance === null ||
        row.available === null ||
        row.reserved_total === null)
    ) {
      context.addIssue({
        code: "custom",
        message: "successful leases require identity, expiry, policy and availability",
      });
    }
    if (
      row.error_code !== null &&
      (row.expires_at !== null ||
        row.minimum_balance !== null ||
        row.available !== null ||
        row.reserved_total !== null)
    ) {
      context.addIssue({
        code: "custom",
        message: "failed lease mutations cannot expose policy or availability fields",
      });
    }
  });

const LeaseMutationRpcRowSchema = LeaseAcquireRpcRowSchema.superRefine((row, context) => {
  if (row.error_code === null && row.status !== "active") {
    context.addIssue({
      code: "custom",
      message: "successful lease mutations require an active lease",
    });
  }
});

const SettleLeaseRpcRowSchema = ChargeReceiptSchema.safeExtend({
  settled_amount: decimal,
}).refine(
  (row) => row.error_code === null || row.allowance_covered === null,
  "failed settlements cannot consume allowance",
);

function leaseRow(row: z.infer<typeof LeaseAcquireRpcRowSchema>, userId: string) {
  const error = row.error_code ?? (row.status === "active" ? null : `${row.status}_lease`);
  return {
    user_id: safeParse(postgresUuid, userId, "leaseRow.user_id"),
    lease_id: error === null ? row.lease_id : null,
    amount: error === null ? row.reserved_amount : null,
    expires_at: error === null ? row.expires_at : null,
    minimum_balance: error === null ? row.minimum_balance : null,
    available: row.available,
    reserved_total: row.reserved_total,
    error,
  };
}

const ReleaseReceiptSchema = z.object({
  status: leaseStatus,
  error_code: z.literal("missing_lease").nullable(),
});

const LeasePricingContextRowSchema = z
  .object({
    catalog_revision_no: safeInteger,
    plan_id: postgresUuid.nullable(),
    plan_key: z.string().min(1).nullable(),
    rate_card: z.string().min(1).nullable(),
    operation: z.string().min(1),
  })
  .strict()
  .superRefine((row, context) => {
    if ((row.plan_id === null) !== (row.plan_key === null)) {
      context.addIssue({
        code: "custom",
        message: "lease plan identity fields are inconsistent",
      });
    }
  });

export type LeaseRow = ReturnType<typeof leaseRow>;
export type ReleaseRow = {
  released: boolean;
  reason: z.infer<typeof leaseStatus> | "missing_lease" | null;
};
export type LeasePricingContextRow = z.infer<typeof LeasePricingContextRowSchema>;

/** Repository for lease lifecycle operations (admission control). */
export class LeaseRepository {
  constructor(private callproc: CallProc) {}

  /** Atomically acquire a lease (hold) — admission control. */
  async createLease(params: {
    userId: string;
    amount: string;
    operationType: string;
    idempotencyKey: string;
    ttlSeconds: number;
    metadata: string;
    feature: string | null;
    measures: string;
    dimensions: string;
    minimumBalance: string | null;
    maxConcurrent: number | null;
    expectedPlanId?: string | null;
    expectedRevisionNo?: number | null;
  }): Promise<LeaseRow> {
    const rows = await this.callproc("create_lease_for_operation", [
      params.userId,
      params.operationType,
      params.amount,
      params.idempotencyKey,
      `${params.ttlSeconds} seconds`,
      params.metadata,
      params.feature,
      params.measures,
      params.dimensions,
      params.minimumBalance,
      params.maxConcurrent,
      params.expectedPlanId ?? null,
      params.expectedRevisionNo ?? null,
    ]);
    const row = safeParse(
      LeaseAcquireRpcRowSchema,
      requireRow(rows, "LeaseRepository.createLease"),
      "LeaseRepository.createLease",
    );
    return leaseRow(row, params.userId);
  }

  /** Charge the actual cost against a lease and mark it settled. */
  async settleLease(params: {
    userId: string;
    leaseId: string;
    amount: string;
    idempotencyKey: string;
    feature: string | null;
    model: string | null;
    region: string | null;
    measures: string;
    dimensions: string;
    metadata: string;
  }): Promise<DeductionRow> {
    const rows = await this.callproc("settle_lease", [
      params.userId,
      params.leaseId,
      params.amount,
      params.idempotencyKey,
      params.feature,
      params.model,
      params.region,
      params.measures,
      params.dimensions,
      params.metadata,
    ]);
    const row = safeParse(
      SettleLeaseRpcRowSchema,
      requireRow(rows, "LeaseRepository.settleLease"),
      "LeaseRepository.settleLease",
    );
    if (row.error_code !== null) return deductionRow(row, params.userId, params.amount);
    const gross = decimalValue(row.settled_amount);
    if (!gross.equals(quantizeMoney(new PricingDecimal(params.amount)))) {
      throw new StoreError("LeaseRepository.settleLease: settled amount differs from the request");
    }
    const covered = decimalValue(row.allowance_covered);
    if (covered.lt(0) || covered.gt(gross)) {
      throw new StoreError("LeaseRepository.settleLease: invalid settlement allowance");
    }
    return deductionRow(row, params.userId, gross.minus(covered).toString());
  }

  /** Return the immutable pricing context captured at lease admission. */
  async getPricingContext(userId: string, leaseId: string): Promise<LeasePricingContextRow | null> {
    const rows = await this.callproc("get_credit_lease_pricing_context", [userId, leaseId]);
    const row = optionalRecordRow(rows, "LeaseRepository.getPricingContext");
    return row === null
      ? null
      : safeParse(LeasePricingContextRowSchema, row, "LeaseRepository.getPricingContext");
  }

  /** Release a lease without charging — idempotent. */
  async releaseLease(userId: string, leaseId: string): Promise<ReleaseRow> {
    const rows = await this.callproc("change_lease", [userId, leaseId, "release"]);
    const receipt = safeParse(
      ReleaseReceiptSchema,
      requireRow(rows, "LeaseRepository.releaseLease"),
      "LeaseRepository.releaseLease",
    );
    const status = receipt.error_code ?? receipt.status;
    return { released: status === "released", reason: status === "released" ? null : status };
  }

  /** Extend an active lease without changing its captured policy snapshot. */
  async renewLease(userId: string, leaseId: string, ttlSeconds: number): Promise<LeaseRow> {
    const rows = await this.callproc("change_lease", [
      userId,
      leaseId,
      "renew",
      `${ttlSeconds} seconds`,
    ]);
    const row = safeParse(
      LeaseMutationRpcRowSchema,
      requireRow(rows, "LeaseRepository.renewLease"),
      "LeaseRepository.renewLease",
    );
    return leaseRow(row, userId);
  }

  /** Expire a bounded batch of leases and release their reservations. */
  async expireLeases(limit: number): Promise<number> {
    const rows = await this.callproc("expire_leases", [limit]);
    const row = safeParse(
      z.object({ expired: z.number().int().nonnegative() }).strict(),
      requireRow(rows, "LeaseRepository.expireLeases"),
      "LeaseRepository.expireLeases",
    );
    return row.expired;
  }
}

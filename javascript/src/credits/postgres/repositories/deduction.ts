import { z } from "zod";
import type { CallProc } from "../../../shared/postgres-types.js";
import {
  postgresUuid,
  requireRecordRow,
  requireRow,
  safeParse,
} from "../../../shared/postgres-validation.js";

const decimal = z.union([z.string().min(1), z.number().finite()] as const);

export const ChargeReceiptSchema = z
  .object({
    charge_id: postgresUuid.nullable(),
    ledger_entry_id: postgresUuid.nullable(),
    allowance_covered: decimal.nullable(),
    balance_after: decimal.nullable(),
    bucket_breakdown: z.record(z.string().min(1), decimal).nullable(),
    replayed: z.boolean(),
    error_code: z.string().min(1).nullable(),
  })
  .strict()
  .superRefine((row, context) => {
    if (
      row.error_code === null &&
      (row.charge_id === null ||
        row.allowance_covered === null ||
        row.balance_after === null ||
        row.bucket_breakdown === null)
    ) {
      context.addIssue({
        code: "custom",
        message: "successful charges require a receipt, allowance, balance and bucket breakdown",
      });
    }
    if (
      row.error_code !== null &&
      (row.charge_id !== null ||
        row.ledger_entry_id !== null ||
        row.balance_after !== null ||
        row.bucket_breakdown !== null ||
        row.replayed)
    ) {
      context.addIssue({
        code: "custom",
        message: "failed charges cannot expose committed fields",
      });
    }
  });

const ChargeRpcRowSchema = ChargeReceiptSchema.safeExtend({
  requested: decimal,
  charged: decimal,
  allowance_covered: decimal,
});

export function deductionRow(
  row: z.infer<typeof ChargeReceiptSchema>,
  userId: string,
  amount: z.infer<typeof decimal>,
) {
  return {
    charge_id: row.charge_id,
    user_id: safeParse(postgresUuid, userId, "deductionRow.user_id"),
    entry_id: row.ledger_entry_id,
    amount,
    allowance_consumed: row.allowance_covered ?? "0",
    balance_after: row.balance_after,
    bucket_breakdown: row.bucket_breakdown,
    idempotent: row.replayed,
    error: row.error_code,
  };
}

const RefundRowSchema = z
  .object({
    refund_entry_id: postgresUuid.nullable(),
    user_id: postgresUuid.nullable(),
    amount: decimal.nullable(),
    new_balance: decimal.nullable(),
    bucket_breakdown: z.record(z.string().min(1), decimal).nullable(),
    error: z.string().min(1).nullable(),
  })
  .strict()
  .superRefine((row, context) => {
    if (
      row.error === null &&
      (row.refund_entry_id === null ||
        row.user_id === null ||
        row.amount === null ||
        row.new_balance === null)
    ) {
      context.addIssue({
        code: "custom",
        message: "successful refunds require identity and balance fields",
      });
    }
    if (row.error !== null && (row.refund_entry_id !== null || row.bucket_breakdown !== null)) {
      context.addIssue({
        code: "custom",
        message: "failed refunds cannot expose committed fields",
      });
    }
  });

const RefundRpcRowSchema = z
  .object({
    entry_id: postgresUuid.nullable(),
    subject_id: postgresUuid.nullable(),
    amount: decimal.nullable(),
    balance_after: decimal.nullable(),
    replayed: z.boolean(),
    error_code: z.string().min(1).nullable(),
  })
  .strict();

const RevokeRowSchema = z
  .object({
    user_id: postgresUuid,
    entry_type: z.string().min(1),
    revoked: decimal,
    balance_after: decimal.nullable(),
    error_code: z.string().min(1).nullable(),
  })
  .strict()
  .superRefine((row, context) => {
    if (row.error_code === null && row.balance_after === null) {
      context.addIssue({
        code: "custom",
        message: "successful revocations require a committed balance",
      });
    }
  });

export type DeductionRow = ReturnType<typeof deductionRow>;
export type RefundRow = z.infer<typeof RefundRowSchema>;
export type RevokeRow = z.infer<typeof RevokeRowSchema>;

const zeroAmount = z.union([z.literal(0), z.string().regex(/^0(?:\.0+)?$/)]);
const UsageRecordRowSchema = z
  .object({
    charge_id: postgresUuid.nullable(),
    requested: decimal,
    ledger_entry_id: z.null(),
    charged: zeroAmount,
    allowance_covered: zeroAmount,
    balance_after: z.null(),
    bucket_breakdown: z.null(),
    replayed: z.boolean(),
    error_code: z.string().min(1).nullable(),
  })
  .strict()
  .superRefine((row, context) => {
    if (row.error_code === null && row.charge_id === null) {
      context.addIssue({
        code: "custom",
        message: "successful usage records require a charge receipt",
      });
    }
    if (row.error_code !== null && (row.charge_id !== null || row.replayed)) {
      context.addIssue({
        code: "custom",
        message: "failed usage records cannot expose committed fields",
      });
    }
  });

export type UsageRecordRow = z.infer<typeof UsageRecordRowSchema>;

/** Typed input for the plan-aware operation charge RPC. */
export interface DeductParams {
  userId: string;
  operation: string;
  amount: string;
  idempotencyKey: string;
  feature: string | null;
  model: string | null;
  region: string | null;
  measures: string;
  dimensions: string;
  metadata: string;
  expectedPlanId?: string | null;
  expectedRevisionNo?: number | null;
}

/** Repository for credit deduction operations. */
export class DeductionRepository {
  constructor(private callproc: CallProc) {}

  private async postUsage(params: DeductParams, disposition: "billable" | "record_only") {
    const rows = await this.callproc("post_usage", [
      params.userId,
      params.operation,
      params.amount,
      params.idempotencyKey,
      disposition,
      params.feature,
      params.model,
      params.region,
      params.metadata,
      params.measures,
      params.dimensions,
      params.expectedPlanId ?? null,
      params.expectedRevisionNo ?? null,
    ]);
    return requireRow(rows, "DeductionRepository.postUsage");
  }

  /** Atomically deduct credits with allowance, entitlement, quota, and credit-policy enforcement. */
  async deductWithAllowance(params: DeductParams): Promise<DeductionRow> {
    const row = safeParse(
      ChargeRpcRowSchema,
      await this.postUsage(params, "billable"),
      "DeductionRepository.deductWithAllowance",
    );
    return deductionRow(row, params.userId, row.charged);
  }

  /** Append a priced usage event without creating another balance debit. */
  async recordUsage(params: DeductParams): Promise<UsageRecordRow> {
    return safeParse(
      UsageRecordRowSchema,
      await this.postUsage(params, "record_only"),
      "DeductionRepository.recordUsage",
    );
  }

  /** Refund a previous credit deduction. */
  async refundCredits(
    entryId: string,
    amount: string | null,
    idempotencyKey: string,
    reason: string | null,
    metadata: string,
  ): Promise<RefundRow> {
    const rows = await this.callproc("refund_credit_by_entry", [
      entryId,
      amount,
      idempotencyKey,
      reason,
      metadata,
    ]);
    const row = safeParse(
      RefundRpcRowSchema,
      requireRow(rows, "DeductionRepository.refundCredits"),
      "DeductionRepository.refundCredits",
    );
    return safeParse(
      RefundRowSchema,
      {
        refund_entry_id: row.entry_id,
        user_id: row.subject_id,
        amount: row.amount,
        new_balance: row.balance_after,
        bucket_breakdown: null,
        error: row.error_code,
      },
      "DeductionRepository.refundCredits",
    );
  }

  /** Revoke credits by transaction type. */
  async revokeCreditsByEntryType(userId: string, entryType: string): Promise<RevokeRow> {
    const rows = await this.callproc("revoke_subject_credits_by_operation", [userId, entryType]);
    const row = requireRecordRow(rows, "DeductionRepository.revokeCreditsByEntryType");
    return safeParse(
      RevokeRowSchema,
      {
        user_id: userId,
        entry_type: entryType,
        revoked: row.revoked,
        balance_after: row.balance_after,
        error_code: row.error_code,
      },
      "DeductionRepository.revokeCreditsByEntryType",
    );
  }
}

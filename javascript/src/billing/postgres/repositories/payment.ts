import { z } from "zod";
import type { QueryFn } from "../../../shared/postgres-types.js";
import { SafeMinorUnitsSchema, BillingTimestamp } from "./schemas.js";
import type { BillingPaymentUpsert } from "../../contracts.js";
import {
  optionalRecordRow,
  postgresUuid,
  requireResultField,
  safeParse,
} from "../../../shared/postgres-validation.js";

const BillingPaymentRowSchema = z.object({
  id: postgresUuid,
  provider: z.string().min(1),
  provider_payment_id: z.string().min(1),
  provider_invoice_id: z.string().nullable(),
  subject_id: postgresUuid,
  amount_minor: SafeMinorUnitsSchema,
  tax_minor: SafeMinorUnitsSchema,
  currency: z.string().regex(/^[A-Z]{3}$/),
  purpose: z.enum(["subscription", "credit_topup"]),
  status: z.enum([
    "pending",
    "requires_action",
    "succeeded",
    "failed",
    "canceled",
    "refunded",
    "partially_refunded",
    "disputed",
  ]),
  provider_updated_at: BillingTimestamp,
  metadata: z.record(z.string(), z.json()),
});
export type BillingPaymentRow = z.infer<typeof BillingPaymentRowSchema>;

export class BillingPaymentRepository {
  constructor(private query: QueryFn) {}
  async upsert(input: BillingPaymentUpsert): Promise<string> {
    const { userId, purpose } = input;
    if (!userId) throw new TypeError("billing payment requires a subject");
    if (purpose !== "subscription" && purpose !== "credit_topup") {
      throw new TypeError("billing payment requires a known purpose");
    }
    const rows = await this.query(
      `SELECT bursar.upsert_billing_payment(
         $1::uuid,$2,$3,$4,$5,$6,$7,$8::bursar.billing_payment_status,$9,$10,$11::jsonb,$12::uuid,$13::uuid
       ) AS id`,
      [
        userId,
        input.provider,
        input.providerPaymentId,
        input.amountMinor,
        input.taxMinor,
        input.currency,
        purpose,
        input.status,
        input.providerUpdatedAt,
        input.providerInvoiceId ?? null,
        JSON.stringify(input.metadata ?? {}),
        input.topupId ?? null,
        input.billingEventId ?? null,
      ],
    );
    return requireResultField(rows, "id", postgresUuid, "BillingPaymentRepository.upsert");
  }
  async getForRefund(
    provider: string,
    providerPaymentId: string,
  ): Promise<BillingPaymentRow | null> {
    const rows = await this.query(
      `SELECT p.*, to_char(p.provider_updated_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS provider_updated_at FROM bursar.get_billing_payment_by_provider($1,$2) p`,
      [provider, providerPaymentId],
    );
    const row = optionalRecordRow(rows, "BillingPaymentRepository.getForRefund");
    return row === null
      ? null
      : safeParse(BillingPaymentRowSchema, row, "BillingPaymentRepository.getForRefund");
  }
}

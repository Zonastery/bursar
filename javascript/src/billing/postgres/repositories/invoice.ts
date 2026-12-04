import { z } from "zod";
import type { QueryFn } from "../../../shared/postgres-types.js";
import type { JsonObject } from "../../../shared/json.js";
import type {
  BillingInvoicePage,
  BillingInvoiceRecord,
  ListBillingInvoicesOptions,
} from "../../types/index.js";
import {
  postgresUuid,
  requireResultField,
  safeParse,
} from "../../../shared/postgres-validation.js";

const safeMinorUnits = z
  .union([z.number().int().nonnegative().safe(), z.string().regex(/^\d+$/)])
  .transform(Number)
  .refine(Number.isSafeInteger, "minor-unit amount exceeds JavaScript's safe integer range");
const optionalTimestamp = z
  .union([
    z.date().refine((value) => !Number.isNaN(value.getTime())),
    z.string().datetime({ offset: true }),
  ])
  .transform((value) => (value instanceof Date ? value.toISOString() : value))
  .nullable();

const InvoiceRowSchema = z
  .object({
    provider: z.string().min(1),
    provider_invoice_id: z.string().min(1),
    status: z.enum(["draft", "open", "paid", "void", "uncollectible"]),
    amount_paid_minor: safeMinorUnits,
    amount_due_minor: safeMinorUnits,
    currency: z.string().regex(/^[A-Z]{3}$/),
    period_start: optionalTimestamp,
    period_end: optionalTimestamp,
  })
  .strict();

export class BillingInvoiceRepository {
  constructor(private query: QueryFn) {}

  async listForUser(
    userId: string,
    options: ListBillingInvoicesOptions = {},
  ): Promise<BillingInvoicePage> {
    const pageSize = options.limit ?? 100;
    if (!Number.isSafeInteger(pageSize) || pageSize < 1 || pageSize > 100) {
      throw new TypeError("invoice limit must be an integer between 1 and 100");
    }
    const beforeSortAt = options.cursor
      ? safeParse(
          z.string().datetime({ offset: true }),
          options.cursor.sortAt,
          "invoice cursor sortAt",
        )
      : null;
    const beforeId = options.cursor
      ? safeParse(postgresUuid, options.cursor.id, "invoice cursor id")
      : null;
    // Format the cursor in PostgreSQL: pg's Date conversion truncates
    // microseconds and can otherwise skip invoices at the page boundary.
    const rows = await this.query(
      `SELECT i.*, to_char(COALESCE(i.period_end, i.created_at) AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS cursor_sort_at
         FROM bursar.list_billing_invoices($1::uuid, $2::timestamptz, $3::uuid, $4) i
         ORDER BY COALESCE(i.period_end, i.created_at) DESC, i.id DESC`,
      [userId, beforeSortAt, beforeId, pageSize + 1],
    );
    const items = rows.slice(0, pageSize).map((row) => {
      const parsed = safeParse(
        InvoiceRowSchema,
        {
          provider: row.provider,
          provider_invoice_id: row.provider_invoice_id,
          status: row.status,
          amount_paid_minor: row.amount_paid_minor,
          amount_due_minor: row.amount_due_minor,
          currency: row.currency,
          period_start: row.period_start,
          period_end: row.period_end,
        },
        "BillingInvoiceRepository.listForUser",
      );
      return {
        provider: parsed.provider,
        providerInvoiceId: parsed.provider_invoice_id,
        status: parsed.status,
        amountPaidMinor: parsed.amount_paid_minor,
        amountDueMinor: parsed.amount_due_minor,
        currency: parsed.currency,
        periodStart: parsed.period_start,
        periodEnd: parsed.period_end,
      } satisfies BillingInvoiceRecord;
    });
    const last = rows[pageSize - 1];
    const nextCursor =
      rows.length > pageSize && last
        ? {
            sortAt: safeParse(
              z.string().datetime({ offset: true }),
              last.cursor_sort_at,
              "BillingInvoiceRepository.listForUser.cursor",
            ),
            id: safeParse(postgresUuid, last.id, "BillingInvoiceRepository.listForUser.id"),
          }
        : null;
    return { items, nextCursor };
  }

  async hasForUser(userId: string, provider: string, providerInvoiceId: string): Promise<boolean> {
    const rows = await this.query("SELECT bursar.has_billing_invoice($1::uuid, $2, $3) AS found", [
      userId,
      provider,
      providerInvoiceId,
    ]);
    return requireResultField(rows, "found", z.boolean(), "BillingInvoiceRepository.hasForUser");
  }

  async upsert(
    subjectId: string,
    provider: string,
    providerInvoiceId: string,
    subscriptionId: string | null,
    status: "draft" | "open" | "paid" | "void" | "uncollectible",
    amountPaidMinor: number,
    amountDueMinor: number,
    currency: string,
    periodStart: string | null,
    periodEnd: string | null,
    metadata: JsonObject,
    providerUpdatedAt: string,
  ): Promise<void> {
    const rows = await this.query(
      `SELECT bursar.upsert_billing_invoice($1::uuid, $2, $3, $4::uuid, $5, $6, $7, $8, $9, $10, $11::jsonb, $12) AS id`,
      [
        subjectId,
        provider,
        providerInvoiceId,
        subscriptionId,
        status,
        amountDueMinor,
        amountPaidMinor,
        currency,
        periodStart,
        periodEnd,
        JSON.stringify(metadata),
        providerUpdatedAt,
      ],
    );
    requireResultField(rows, "id", postgresUuid, "BillingInvoiceRepository.upsert");
  }
}

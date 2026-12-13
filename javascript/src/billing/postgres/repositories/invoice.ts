import { z } from "zod";
import type { QueryFn } from "../../../shared/postgres-types.js";
import type { BillingInvoiceUpsert } from "../../contracts.js";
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
import { SafeMinorUnitsSchema, BillingTimestamp } from "./schemas.js";

const InvoiceRowSchema = z.object({
  provider: z.string().min(1),
  provider_invoice_id: z.string().min(1),
  status: z.enum(["draft", "open", "paid", "void", "uncollectible"]),
  amount_paid_minor: SafeMinorUnitsSchema,
  amount_due_minor: SafeMinorUnitsSchema,
  currency: z.string().regex(/^[A-Z]{3}$/),
  period_start: BillingTimestamp.nullable(),
  period_end: BillingTimestamp.nullable(),
  created_at: BillingTimestamp,
});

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
      `SELECT i.*,
         to_char(COALESCE(i.period_end, i.created_at) AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS cursor_sort_at
         FROM bursar.list_billing_invoices($1::uuid, $2::timestamptz, $3::uuid, $4) i
         ORDER BY COALESCE(i.period_end, i.created_at) DESC, i.id DESC`,
      [userId, beforeSortAt, beforeId, pageSize + 1],
    );
    const items = rows.slice(0, pageSize).map((row) => {
      const parsed = safeParse(InvoiceRowSchema, row, "BillingInvoiceRepository.listForUser");
      return {
        provider: parsed.provider,
        providerInvoiceId: parsed.provider_invoice_id,
        status: parsed.status,
        amountPaidMinor: parsed.amount_paid_minor,
        amountDueMinor: parsed.amount_due_minor,
        currency: parsed.currency,
        periodStart: parsed.period_start,
        periodEnd: parsed.period_end,
        createdAt: parsed.created_at,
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

  async upsert(input: BillingInvoiceUpsert, subscriptionId: string | null): Promise<void> {
    const rows = await this.query(
      `SELECT bursar.upsert_billing_invoice($1::uuid, $2, $3, $4::uuid, $5, $6, $7, $8, $9, $10, $11::jsonb, $12) AS id`,
      [
        input.userId,
        input.provider,
        input.providerInvoiceId,
        subscriptionId,
        input.status,
        input.amountDueMinor,
        input.amountPaidMinor,
        input.currency,
        input.periodStart ?? null,
        input.periodEnd ?? null,
        JSON.stringify(input.metadata ?? {}),
        input.providerUpdatedAt,
      ],
    );
    requireResultField(rows, "id", postgresUuid, "BillingInvoiceRepository.upsert");
  }
}

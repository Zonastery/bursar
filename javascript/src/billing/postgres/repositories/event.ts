import { z } from "zod";
import type { QueryFn } from "../../../shared/postgres-types.js";
import type { BillingEventClaim } from "../../types/index.js";
import {
  pgBoolean,
  postgresUuid,
  requireRecordRow,
  requireResultField,
  safeParse,
} from "../../../shared/postgres-validation.js";

const BillingEventRowSchema = z.discriminatedUnion("result", [
  z.object({ result: z.literal("claimed"), event_id: postgresUuid, claim_token: postgresUuid }),
  z.object({ result: z.literal("invalid_request"), event_id: z.null(), claim_token: z.null() }),
  z.object({
    result: z.enum(["duplicate", "busy", "idempotency_conflict", "max_retries_exceeded"]),
    event_id: postgresUuid,
    claim_token: z.null(),
  }),
]);

/** Repository for billing event lifecycle operations. */
export class BillingEventRepository {
  constructor(private query: QueryFn) {}

  /** Claim a billing event for processing (idempotent claim). */
  async claim(
    provider: string,
    eventId: string,
    eventType: string,
    metadata: string,
  ): Promise<BillingEventClaim> {
    const rows = await this.query("SELECT * FROM bursar.claim_billing_event($1, $2, $3, $4)", [
      provider,
      eventId,
      eventType,
      metadata,
    ]);
    const context = "BillingEventRepository.claim";
    const row = safeParse(BillingEventRowSchema, requireRecordRow(rows, context), context, {
      indeterminate: true,
    });
    const status = row.result;
    if (status === "claimed")
      return { status, claimToken: row.claim_token, billingEventId: row.event_id };
    if (status === "idempotency_conflict" || status === "max_retries_exceeded") {
      return { status, billingEventId: row.event_id };
    }
    return { status };
  }

  /** Mark a billing event as completed. */
  async complete(provider: string, eventId: string, claimToken: string): Promise<boolean> {
    const rows = await this.query(
      "SELECT bursar.finish_billing_event($1, $2, $3::uuid, 'completed') AS completed",
      [provider, eventId, claimToken],
    );
    return requireResultField(rows, "completed", pgBoolean, "BillingEventRepository.complete");
  }

  /** Mark a billing event as failed. */
  async fail(
    provider: string,
    eventId: string,
    claimToken: string,
    error?: string,
  ): Promise<boolean> {
    const rows = await this.query(
      "SELECT bursar.finish_billing_event($1, $2, $3::uuid, 'failed', $4) AS failed",
      [provider, eventId, claimToken, error ?? null],
    );
    return requireResultField(rows, "failed", pgBoolean, "BillingEventRepository.fail");
  }
}

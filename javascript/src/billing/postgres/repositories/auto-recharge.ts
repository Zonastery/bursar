import { z } from "zod";
import { Decimal } from "decimal.js";
import { PricingDecimal } from "../../../pricing-decimal.js";
import type { QueryFn } from "../../../shared/postgres-types.js";
import {
  optionalRecordRow,
  pgBoolean,
  postgresUuid,
  requireResultField,
  safeParse,
} from "../../../shared/postgres-validation.js";
import { optionalBoundedDiagnosticMessage } from "../../../shared/diagnostics.js";
import type { AutoRechargeAttemptUpdate } from "../../contracts.js";
import type {
  AutoRechargeDecision,
  BillingAutoRechargeAttempt,
  BillingAutoRechargeStatus,
} from "../../types/index.js";

const decision = z.enum([
  "disabled",
  "paused",
  "terms_changed",
  "already_processing",
  "above_threshold",
  "cooling_down",
  "limit_reached",
  "due",
]);
const integer = z
  .union([z.number(), z.string().regex(/^\d+$/)])
  .transform(Number)
  .pipe(z.number().int().nonnegative().safe());
const positive = integer.pipe(z.number().positive());
const timestamp = z
  .union([z.date(), z.string().datetime({ offset: true })])
  .transform((value) => new Date(value).toISOString());
const amount = z
  .union([z.instanceof(Decimal), z.string(), z.number()])
  .transform((value) => new PricingDecimal(value))
  .refine((value) => value.isFinite() && !value.isNegative());
const statusRow = z.object({
  enabled: pgBoolean,
  state: z.enum(["disabled", "active", "paused"]),
  decision,
  provider: z.string().min(1),
  provider_product_id: z.string().min(1),
  threshold: amount,
  topup_key: z.string().min(1),
  quantity: positive,
  max_recharges: positive,
  window_start: timestamp,
  window_end: timestamp,
  recharges_in_window: integer,
  paused_reason: z.string().nullable(),
  pending_attempt_id: postgresUuid.nullable(),
});
const attemptRow = z.object({
  id: postgresUuid,
  subject_id: postgresUuid,
  provider: z.string().min(1),
  provider_product_id: z.string().min(1),
  quantity: positive,
  quoted_amount_minor: integer,
  currency: z.string().regex(/^[A-Z]{3}$/),
  tax_behavior: z.enum(["inclusive", "exclusive", "unspecified"]),
});

export class BillingAutoRechargeRepository {
  constructor(private readonly query: QueryFn) {}

  async decision(userId: string): Promise<AutoRechargeDecision> {
    return requireResultField(
      await this.query("SELECT bursar.auto_recharge_decision($1::uuid) AS decision", [userId]),
      "decision",
      decision,
      "autoRechargeDecision",
    );
  }

  async status(userId: string, provider: string | null): Promise<BillingAutoRechargeStatus | null> {
    const raw = optionalRecordRow(
      await this.query("SELECT * FROM bursar.get_auto_recharge_status($1::uuid,$2)", [
        userId,
        provider,
      ]),
      "autoRechargeStatus",
    );
    if (!raw) return null;
    const row = safeParse(statusRow, raw, "autoRechargeStatus");
    return {
      enabled: row.enabled,
      state: row.state,
      decision: row.decision,
      provider: row.provider,
      providerProductId: row.provider_product_id,
      thresholdCredits: row.threshold,
      topupKey: row.topup_key,
      quantity: row.quantity,
      maxRecharges: row.max_recharges,
      windowStart: row.window_start,
      windowEnd: row.window_end,
      rechargesInWindow: row.recharges_in_window,
      suspendedReason:
        row.paused_reason ?? (row.decision === "terms_changed" ? "terms_changed" : null),
      pendingAttemptId: row.pending_attempt_id,
    };
  }

  async enable(
    userId: string,
    provider: string,
    topupKey: string | null,
    quantity: number | null,
    threshold: Decimal | null,
  ): Promise<string> {
    return requireResultField(
      await this.query("SELECT bursar.enable_auto_recharge($1::uuid,$2,$3,$4,$5) AS outcome", [
        userId,
        provider,
        topupKey,
        quantity,
        threshold?.toString() ?? null,
      ]),
      "outcome",
      z.enum(["enabled", "not_configured", "out_of_range"]),
      "enableAutoRecharge",
    );
  }

  async disable(userId: string): Promise<boolean> {
    return requireResultField(
      await this.query("SELECT bursar.disable_auto_recharge($1::uuid) AS updated", [userId]),
      "updated",
      pgBoolean,
      "disableAutoRecharge",
    );
  }

  async pause(userId: string, reason: string): Promise<boolean> {
    return requireResultField(
      await this.query("SELECT bursar.pause_auto_recharge($1::uuid,$2) AS updated", [
        userId,
        reason,
      ]),
      "updated",
      pgBoolean,
      "pauseAutoRecharge",
    );
  }

  async resume(userId: string): Promise<boolean> {
    return requireResultField(
      await this.query("SELECT bursar.resume_auto_recharge($1::uuid) AS updated", [userId]),
      "updated",
      pgBoolean,
      "resumeAutoRecharge",
    );
  }

  async listDue(after: string | null, limit: number): Promise<string[]> {
    return (
      await this.query("SELECT * FROM bursar.list_due_auto_recharges($1::uuid,$2)", [after, limit])
    ).map((row) => safeParse(postgresUuid, row.subject_id, "listDueAutoRecharges"));
  }

  async claimAttempt(userId: string): Promise<BillingAutoRechargeAttempt | null> {
    const raw = optionalRecordRow(
      await this.query("SELECT * FROM bursar.claim_auto_recharge_attempt($1::uuid)", [userId]),
      "claimAutoRechargeAttempt",
    );
    if (!raw) return null;
    const row = safeParse(attemptRow, raw, "claimAutoRechargeAttempt");
    return {
      id: row.id,
      userId: row.subject_id,
      provider: row.provider,
      providerProductId: row.provider_product_id,
      quantity: row.quantity,
      quotedAmountMinor: row.quoted_amount_minor,
      currency: row.currency,
      taxBehavior: row.tax_behavior,
    };
  }

  async updateAttempt(input: AutoRechargeAttemptUpdate): Promise<boolean> {
    const rows = await this.query(
      "SELECT bursar.advance_auto_recharge_attempt($1::uuid,$2::uuid,$3::bursar.recharge_attempt_status,$4,$5,$6) AS updated",
      [
        input.userId,
        input.id,
        input.state,
        input.providerAttemptId ?? null,
        input.failureCode ?? null,
        optionalBoundedDiagnosticMessage(input.failureMessage),
      ],
    );
    return requireResultField(rows, "updated", pgBoolean, "updateAutoRechargeAttempt");
  }
}

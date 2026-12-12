import { Decimal } from "decimal.js";
import { PricingDecimal } from "../../../pricing-decimal.js";
import { z } from "zod";
import { StoreError } from "../../../errors.js";
import type { QueryFn } from "../../../shared/postgres-types.js";
import type { PostgresRow } from "../../../shared/json.js";
import type {
  AutoRechargeAttemptUpdate,
  AutoRechargeProviderPaymentUpdate,
} from "../../contracts.js";
import type { BillingAutoRechargeAttempt, BillingAutoRechargeProfile } from "../../types/index.js";
import { optionalBoundedDiagnosticMessage } from "../../../shared/diagnostics.js";
import {
  optionalRecordRow,
  pgBoolean,
  postgresUuid,
  requireResultField,
  safeParse,
} from "../../../shared/postgres-validation.js";

const safeNonnegativeInteger = z
  .union([z.number(), z.string().regex(/^\d+$/)])
  .transform(Number)
  .pipe(z.number().int().nonnegative().max(Number.MAX_SAFE_INTEGER));
const positiveInteger = safeNonnegativeInteger.pipe(z.number().positive());
const timestamp = z
  .union([
    z.date().refine((value) => !Number.isNaN(value.getTime())),
    z.string().datetime({ offset: true }),
  ])
  .transform((value) => (value instanceof Date ? value : new Date(value)).toISOString());
const decimal = z
  .union([z.instanceof(Decimal), z.string().min(1), z.number().finite()])
  .transform((value) => new PricingDecimal(value))
  .refine((value) => value.isFinite() && !value.isNegative(), "expected a non-negative decimal");

const ProfileRowSchema = z
  .object({
    subject_id: postgresUuid,
    enabled: pgBoolean,
    armed: pgBoolean,
    state: z.enum(["disabled", "active", "paused"]),
    provider: z.string().min(1).nullable(),
    topup_id: postgresUuid.nullable(),
    topup_key: z.string().min(1).nullable(),
    quantity: positiveInteger,
    threshold: decimal,
    max_charges_per_window: positiveInteger.nullable(),
    window_unit: z.enum(["second", "minute", "hour", "day", "week", "month", "year"]),
    window_count: positiveInteger,
    window_anchor: z.enum(["calendar", "rolling"]),
    window_timezone: z.string().min(1),
    updated_at: timestamp,
  })
  .strict()
  .superRefine((row, ctx) => {
    if (row.enabled !== (row.state !== "disabled")) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: "enabled and state are inconsistent",
      });
    }
    if (row.enabled && (row.provider === null || row.topup_id === null)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: "enabled profile requires provider and topup_id",
      });
    }
  });

const AttemptStateSchema = z.enum([
  "claimed",
  "submitted",
  "processing",
  "unknown",
  "succeeded",
  "failed",
  "action_required",
]);
const AttemptRowSchema = z
  .object({
    id: postgresUuid,
    subject_id: postgresUuid,
    provider: z.string().min(1),
    idempotency_key: z.string().min(1),
    provider_attempt_id: z.string().min(1).nullable(),
    topup_id: postgresUuid,
    quantity: positiveInteger,
    state: AttemptStateSchema,
    window_start: timestamp,
    window_end: timestamp,
    quoted_amount_minor: safeNonnegativeInteger.nullable(),
    currency: z
      .string()
      .regex(/^[A-Z]{3}$/)
      .nullable(),
    failure_code: z.string().min(1).nullable(),
    failure_message: z.string().min(1).nullable(),
    metadata: z.record(z.string(), z.json()),
    created_at: timestamp,
    updated_at: timestamp,
  })
  .strict()
  .superRefine((row, ctx) => {
    if (new Date(row.window_end).getTime() <= new Date(row.window_start).getTime()) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: "window_end must be later than window_start",
      });
    }
    if ((row.quoted_amount_minor === null) !== (row.currency === null)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: "quoted_amount_minor and currency must be present together",
      });
    }
  });

const AdvanceOutcomeSchema = z.enum(["advanced", "not_found", "rejected"]);

function attemptOutcome(rows: PostgresRow[]) {
  return requireResultField(
    rows,
    "outcome",
    AdvanceOutcomeSchema,
    "BillingAutoRechargeRepository.advanceAttempt",
  );
}

function projectProfile(row: PostgresRow) {
  return {
    subject_id: row.subject_id,
    enabled: row.enabled,
    armed: row.armed,
    state: row.state,
    provider: row.provider,
    topup_id: row.topup_id,
    topup_key: row.topup_key ?? null,
    quantity: row.quantity,
    threshold: row.threshold,
    max_charges_per_window: row.max_charges_per_window,
    window_unit: row.window_unit,
    window_count: row.window_count,
    window_anchor: row.window_anchor,
    window_timezone: row.window_timezone,
    updated_at: row.updated_at,
  };
}

function projectAttempt(row: PostgresRow) {
  return {
    id: row.id,
    subject_id: row.subject_id,
    provider: row.provider,
    idempotency_key: row.idempotency_key,
    provider_attempt_id: row.provider_attempt_id,
    topup_id: row.topup_id,
    quantity: row.quantity,
    state: row.state,
    window_start: row.window_start,
    window_end: row.window_end,
    quoted_amount_minor: row.quoted_amount_minor,
    currency: row.currency,
    failure_code: row.failure_code,
    failure_message: row.failure_message,
    metadata: row.metadata,
    created_at: row.created_at,
    updated_at: row.updated_at,
  };
}

function profileFromRow(row: PostgresRow): BillingAutoRechargeProfile {
  const parsed = safeParse(
    ProfileRowSchema,
    projectProfile(row),
    "BillingAutoRechargeRepository.profile",
  );
  return {
    userId: parsed.subject_id,
    enabled: parsed.enabled,
    armed: parsed.armed,
    state: parsed.state,
    provider: parsed.provider,
    topupId: parsed.topup_id,
    topupKey: parsed.topup_key,
    quantity: parsed.quantity,
    threshold: parsed.threshold,
    maxChargesPerWindow: parsed.max_charges_per_window,
    windowUnit: parsed.window_unit,
    windowCount: parsed.window_count,
    windowAnchor: parsed.window_anchor,
    windowTimezone: parsed.window_timezone,
    updatedAt: parsed.updated_at,
  };
}

function attemptFromRow(row: PostgresRow): BillingAutoRechargeAttempt {
  const parsed = safeParse(
    AttemptRowSchema,
    projectAttempt(row),
    "BillingAutoRechargeRepository.attempt",
  );
  return {
    id: parsed.id,
    userId: parsed.subject_id,
    provider: parsed.provider,
    idempotencyKey: parsed.idempotency_key,
    providerAttemptId: parsed.provider_attempt_id,
    topupId: parsed.topup_id,
    quantity: parsed.quantity,
    state: parsed.state,
    windowStart: parsed.window_start,
    windowEnd: parsed.window_end,
    quotedAmountMinor: parsed.quoted_amount_minor,
    currency: parsed.currency,
    failureCode: parsed.failure_code,
    failureMessage: parsed.failure_message,
    metadata: parsed.metadata,
    createdAt: parsed.created_at,
    updatedAt: parsed.updated_at,
  };
}

export class BillingAutoRechargeRepository {
  constructor(private readonly query: QueryFn) {}

  async getProfile(userId: string): Promise<BillingAutoRechargeProfile | null> {
    const rows = await this.query("SELECT * FROM bursar.get_auto_recharge_profile($1::uuid)", [
      userId,
    ]);
    const row = optionalRecordRow(rows, "BillingAutoRechargeRepository.getProfile");
    return row === null ? null : profileFromRow(row);
  }

  async resumeProfile(profile: BillingAutoRechargeProfile): Promise<boolean> {
    const rows = await this.query(
      "SELECT bursar.resume_auto_recharge_profile($1::uuid, $2, $3::uuid, $4, $5) AS updated",
      [
        profile.userId,
        profile.provider,
        profile.topupId,
        profile.quantity,
        profile.threshold.toString(),
      ],
    );
    return requireResultField(
      rows,
      "updated",
      pgBoolean,
      "BillingAutoRechargeRepository.resumeProfile",
    );
  }

  async upsertProfile(
    profile: BillingAutoRechargeProfile,
    options: { resetCooldown?: boolean } = {},
  ): Promise<void> {
    // Keep the exported compatibility option on the same resume transition.
    if (options.resetCooldown) {
      if (!(await this.resumeProfile(profile)))
        throw new StoreError(`auto-recharge profile update rejected: ${profile.userId}`);
      return;
    }
    const rows = await this.query(
      `SELECT bursar.upsert_auto_recharge_profile(
         $1::uuid, $2, $3, $4::uuid, $5, $6, $7, $8, $9, $10, $11, $12, $13
       ) AS updated`,
      [
        profile.userId,
        profile.enabled,
        profile.provider,
        profile.topupId,
        profile.quantity,
        profile.threshold.toString(),
        profile.maxChargesPerWindow,
        profile.windowUnit,
        profile.windowCount,
        profile.windowAnchor,
        profile.windowTimezone,
        profile.armed,
        profile.state,
      ],
    );
    if (
      !requireResultField(rows, "updated", pgBoolean, "BillingAutoRechargeRepository.upsertProfile")
    ) {
      throw new StoreError(`auto-recharge profile update rejected: ${profile.userId}`);
    }
  }

  async claimAttempt(input: {
    userId: string;
    idempotencyKey: string;
    expectedProductId: string;
    expectedQuantity: number;
    expectedTopupKey: string;
  }): Promise<BillingAutoRechargeAttempt | null> {
    const rows = await this.query(
      "SELECT * FROM bursar.claim_auto_recharge_attempt($1::uuid, $2, $3, $4, $5)",
      [
        input.userId,
        input.idempotencyKey,
        input.expectedProductId,
        input.expectedQuantity,
        input.expectedTopupKey,
      ],
    );
    const row = optionalRecordRow(rows, "BillingAutoRechargeRepository.claimAttempt");
    return row === null ? null : attemptFromRow(row);
  }

  async updateAttempt(input: AutoRechargeAttemptUpdate): Promise<void> {
    const rows = await this.query(
      `SELECT bursar.advance_auto_recharge_attempt(
         $1::uuid, $2::bursar.recharge_attempt_status, $3, $4, $5, $6::jsonb
       ) AS outcome`,
      [
        input.id,
        safeParse(AttemptStateSchema, input.state, "BillingAutoRechargeRepository.updateAttempt"),
        input.providerAttemptId ?? null,
        input.failureCode ?? null,
        optionalBoundedDiagnosticMessage(input.failureMessage),
        JSON.stringify(input.metadata ?? {}),
      ],
    );
    const outcome = attemptOutcome(rows);
    if (outcome === "not_found") {
      throw new StoreError(`auto-recharge attempt not found: ${input.id}`, {
        details: { attemptId: input.id },
      });
    }
    if (outcome === "rejected") {
      throw new StoreError(`auto-recharge attempt transition rejected: ${input.id}`, {
        details: { attemptId: input.id, requestedState: input.state },
      });
    }
  }

  async updateAttemptByProviderPayment(input: AutoRechargeProviderPaymentUpdate): Promise<boolean> {
    // PostgreSQL checks the payment binding and expected identities under the
    // same row lock as the transition, including late provider notifications.
    const rows = await this.query(
      `SELECT bursar.advance_auto_recharge_attempt(
         $1::uuid, $2::bursar.recharge_attempt_status, $3, $4, $5, $6::jsonb, $7, $8, $9
       ) AS outcome`,
      [
        null,
        safeParse(
          AttemptStateSchema,
          input.state,
          "BillingAutoRechargeRepository.updateAttemptByProviderPayment",
        ),
        input.providerPaymentId,
        input.failureCode ?? null,
        optionalBoundedDiagnosticMessage(input.failureMessage),
        "{}",
        input.provider,
        input.expectedAttemptId ?? null,
        input.expectedUserId ?? null,
      ],
    );
    const outcome = attemptOutcome(rows);
    if (outcome === "rejected") {
      throw new StoreError("auto-recharge attempt transition rejected", {
        details: { requestedState: input.state },
      });
    }
    return outcome === "advanced";
  }

  async operationalWindow(userId: string): Promise<{
    maxRecharges: number;
    windowStart: string;
    windowEnd: string;
    count: number;
  } | null> {
    const rows = await this.query(
      "SELECT * FROM bursar.get_auto_recharge_operational_window($1::uuid)",
      [userId],
    );
    const row = optionalRecordRow(rows, "BillingAutoRechargeRepository.operationalWindow");
    if (!row) return null;
    return {
      maxRecharges: safeParse(positiveInteger, row.max_recharges, "auto-recharge max"),
      windowStart: safeParse(timestamp, row.window_start, "auto-recharge window start"),
      windowEnd: safeParse(timestamp, row.window_end, "auto-recharge window end"),
      count: safeParse(safeNonnegativeInteger, row.attempt_count, "auto-recharge attempt count"),
    };
  }

  async countAttempts(userId: string, since: string | Date): Promise<number> {
    const sinceDate = since instanceof Date ? since : new Date(since);
    if (Number.isNaN(sinceDate.getTime())) {
      throw new TypeError("auto-recharge attempt boundary must be a valid instant");
    }
    const rows = await this.query(
      `SELECT bursar.count_auto_recharge_attempts($1::uuid, $2::timestamptz) AS count`,
      [userId, sinceDate.toISOString()],
    );
    return requireResultField(
      rows,
      "count",
      z
        .union([z.number(), z.string().regex(/^\d+$/)])
        .transform(Number)
        .pipe(z.number().int().nonnegative().safe()),
      "BillingAutoRechargeRepository.countAttempts",
    );
  }
}

import { z } from "zod";
import {
  SUBSCRIPTION_STATUS,
  type BillingSubscriptionState,
  type BillingSubscriptionStatus,
  type SubscriptionEntitlementOutcome,
} from "../../types/subscriptions.js";
import type { QueryFn } from "../../../shared/postgres-types.js";
import type { JsonObject, PostgresRow } from "../../../shared/json.js";
import { utcTimestamp } from "../../../shared/timestamp.js";
import { StoreError } from "../../../errors.js";
import {
  optionalRecordRow,
  pgBoolean,
  postgresUuid,
  requireResultField,
  safeParse,
} from "../../../shared/postgres-validation.js";

const timestamp = z
  .union([
    z.date().refine((value) => !Number.isNaN(value.getTime())),
    z.string().datetime({ offset: true }),
  ])
  .transform((value) =>
    value instanceof Date
      ? value.toISOString()
      : utcTimestamp(value).replace(/(\.\d{3})000Z$/, "$1Z"),
  );
const SubscriptionStatusSchema = z.enum(SUBSCRIPTION_STATUS);
const SubscriptionEntitlementOutcomeSchema = z.enum(["applied", "revoked", "preserved", "stale"]);
const PersistedSubscriptionRowSchema = z.object({
  id: postgresUuid,
  subject_id: postgresUuid,
  provider: z.string().min(1),
  provider_subscription_id: z.string().min(1),
  provider_customer_id: z.string().min(1).nullable(),
  offer_id: postgresUuid,
  catalog_revision_id: postgresUuid,
  status: SubscriptionStatusSchema,
  current_period_start: timestamp.nullable(),
  current_period_end: timestamp.nullable(),
  trial_end: timestamp.nullable(),
  cancel_at: timestamp.nullable(),
  ended_at: timestamp.nullable(),
  grace_ends_at: timestamp.nullable(),
  grace_expired_at: timestamp.nullable(),
  provider_updated_at: timestamp,
  cancel_at_period_end: pgBoolean,
  metadata: z.record(z.string(), z.json()),
});

const SubscriptionRowSchema = PersistedSubscriptionRowSchema.extend({
  offer_key: z.string().min(1),
  plan_id: postgresUuid,
  plan_key: z.string().min(1),
  billing_unit: z.enum(["day", "week", "month", "year"]),
  billing_count: z.number().int().positive(),
  cycle_grant_amount: z.union([z.string(), z.number()]).nullable().optional(),
});

export type SubscriptionRow = z.infer<typeof SubscriptionRowSchema>;

function parseSubscription(row: PostgresRow): SubscriptionRow {
  // A failed LEFT JOIN must not make a persisted subscription disappear.
  if (row.offer_key == null) {
    const persisted = safeParse(
      PersistedSubscriptionRowSchema,
      row,
      "BillingSubscriptionRepository.subscription",
    );
    throw new StoreError("Billing subscription offer context is missing", {
      details: { offerId: persisted.offer_id, catalogRevisionId: persisted.catalog_revision_id },
    });
  }
  return safeParse(SubscriptionRowSchema, row, "BillingSubscriptionRepository.subscription");
}

function subscriptionWithOfferSql(source: string): string {
  // Drivers commonly parse timestamptz into JS Dates, truncating microseconds.
  // Preserve every timestamp that can be read back into a subsequent upsert.
  const exactTimestamps = [
    "current_period_start",
    "current_period_end",
    "trial_end",
    "cancel_at",
    "ended_at",
    "grace_ends_at",
    "grace_expired_at",
    "provider_updated_at",
  ]
    .map(
      (column) =>
        `to_char(s.${column} AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS ${column}`,
    )
    .join(", ");
  return `SELECT s.*, ${exactTimestamps},
    offer.offer_key, offer.plan_id, offer.plan_key, offer.billing_unit, offer.billing_count, offer.cycle_grant_amount
    FROM ${source} s
    LEFT JOIN bursar.catalog_offer_context AS offer USING (offer_id, catalog_revision_id)`;
}

export class BillingSubscriptionRepository {
  constructor(private query: QueryFn) {}

  async upsert(state: BillingSubscriptionState): Promise<void> {
    const provider = state.provider;
    const providerSubscriptionId = state.providerSubscriptionId;
    const userId = state.userId;
    if (!userId || !provider || !providerSubscriptionId) {
      throw new TypeError("subscription.upsert: subject, provider and subscription are required");
    }

    const providerUpdatedAt = safeParse(
      timestamp,
      state.providerUpdatedAt,
      "BillingSubscriptionRepository.upsert.providerUpdatedAt",
    );

    const rows = await this.query(
      "SELECT bursar.upsert_billing_subscription($1::uuid,$2,$3,$4,$5::uuid,$6::bursar.billing_subscription_status,$7,$8,$9,$10::jsonb,$11,$12,$13,$14,$15,$16::uuid,$17) AS id",
      [
        userId,
        provider,
        providerSubscriptionId,
        state.providerCustomerId ?? null,
        state.offerId ?? null,
        state.status,
        state.currentPeriodStart ?? null,
        state.currentPeriodEnd ?? null,
        state.cancelAtPeriodEnd,
        JSON.stringify(state.metadata ?? {}),
        state.trialEnd ?? null,
        state.cancelAt ?? null,
        state.endedAt ?? null,
        providerUpdatedAt,
        state.graceEndsAt ?? null,
        state.billingEventId ?? null,
        state.offerKey ?? null,
      ],
    );
    if (rows.length === 1 && rows[0]?.id === null) {
      throw new StoreError("A blocking subscription already exists for this provider", {
        details: { reason: "blocking_subscription_conflict" },
      });
    }
    requireResultField(rows, "id", postgresUuid, "BillingSubscriptionRepository.upsert");
  }

  async get(provider: string, providerSubscriptionId: string): Promise<SubscriptionRow | null> {
    const rows = await this.query(
      subscriptionWithOfferSql("bursar.list_billing_subscriptions(NULL::uuid, $1, $2)"),
      [provider, providerSubscriptionId],
    );
    const row = optionalRecordRow(rows, "BillingSubscriptionRepository.get");
    return row === null ? null : parseSubscription(row);
  }
  async getUserSubscription(userId: string, statuses?: string[]): Promise<SubscriptionRow | null> {
    const allowed = safeParse(
      z.array(SubscriptionStatusSchema),
      statuses ?? ["active", "trialing"],
      "BillingSubscriptionRepository.getUserSubscription.statuses",
    );
    const rows = await this.query(
      `${subscriptionWithOfferSql("bursar.list_billing_subscriptions($1::uuid)")}
       WHERE s.status::text = ANY($2::text[])
       ORDER BY CASE WHEN s.status::text IN ('canceled', 'expired', 'incomplete_expired') THEN 1 ELSE 0 END,
                s.provider_updated_at DESC, s.id DESC LIMIT 1`,
      [userId, allowed],
    );
    const row = optionalRecordRow(rows, "BillingSubscriptionRepository.getUserSubscription");
    return row === null ? null : parseSubscription(row);
  }
  async getUserSubscriptions(userId: string): Promise<SubscriptionRow[]> {
    const rows = await this.query(
      `${subscriptionWithOfferSql("bursar.list_billing_subscriptions($1::uuid)")} ORDER BY s.created_at, s.id`,
      [userId],
    );
    return rows.map(parseSubscription);
  }

  async listExpiredGraceSubscriptions(now: string, limit = 100): Promise<SubscriptionRow[]> {
    const rows = await this.query(
      `${subscriptionWithOfferSql("bursar.list_expired_grace_subscriptions($1, $2)")} ORDER BY s.grace_ends_at, s.id`,
      [now, limit],
    );
    return rows.map(parseSubscription);
  }

  async reconcileEntitlement(
    subjectId: string,
    subscriptionId: string,
    billingEventId: string,
    expectedStatus: BillingSubscriptionStatus,
    expectedProviderUpdatedAt: string,
    planAssignedAt: Date | string | null,
    applyEntitlement: boolean,
    reason: string,
  ): Promise<SubscriptionEntitlementOutcome> {
    const expectedTimestamp = safeParse(
      timestamp,
      expectedProviderUpdatedAt,
      "BillingSubscriptionRepository.reconcileEntitlement.expectedProviderUpdatedAt",
    );
    const assignmentTimestamp =
      planAssignedAt === null
        ? null
        : safeParse(
            timestamp,
            planAssignedAt,
            "BillingSubscriptionRepository.reconcileEntitlement.planAssignedAt",
          );
    const rows = await this.query(
      `SELECT bursar.reconcile_subscription_entitlement(
         $1::uuid, $2::uuid, $3::uuid, $4::bursar.billing_subscription_status,
         $5::timestamptz, $6::timestamptz, $7, $8
       ) AS outcome`,
      [
        subjectId,
        subscriptionId,
        billingEventId,
        expectedStatus,
        expectedTimestamp,
        assignmentTimestamp,
        applyEntitlement,
        reason,
      ],
    );
    return requireResultField(
      rows,
      "outcome",
      SubscriptionEntitlementOutcomeSchema,
      "BillingSubscriptionRepository.reconcileEntitlement",
    );
  }

  async expireGracePeriod(
    subjectId: string,
    subscriptionId: string,
    expectedGraceEndsAt: string,
    expiredAt: string,
  ): Promise<boolean> {
    const rows = await this.query(
      `SELECT bursar.expire_subscription_grace_period($1::uuid, $2::uuid, $3, $4) AS expired`,
      [subjectId, subscriptionId, expectedGraceEndsAt, expiredAt],
    );
    return requireResultField(
      rows,
      "expired",
      pgBoolean,
      "BillingSubscriptionRepository.expireGracePeriod",
    );
  }

  async recordConflict(input: {
    userId?: string | null;
    provider: string;
    duplicateSubscriptionId: string;
    existingSubscriptionId?: string | null;
    eventId?: string | null;
    metadata?: JsonObject;
  }): Promise<string> {
    const rows = await this.query(
      `SELECT bursar.record_subscription_conflict(
         $1::uuid, $2, $3, $4, $5, $6::jsonb
       ) AS id`,
      [
        input.userId ?? null,
        input.provider,
        input.duplicateSubscriptionId,
        input.existingSubscriptionId ?? null,
        input.eventId ?? null,
        JSON.stringify(input.metadata ?? {}),
      ],
    );
    return requireResultField(
      rows,
      "id",
      z.union([z.string().min(1), z.number().int()]).transform(String),
      "BillingSubscriptionRepository.recordConflict",
    );
  }
}

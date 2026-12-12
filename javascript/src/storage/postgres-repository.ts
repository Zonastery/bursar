import { z } from "zod";

import { normalizeTenantId } from "../shared/postgres-client.js";
import { utcTimestamp } from "../shared/timestamp.js";
import { rawUsageJson } from "./raw-json.js";
import { safeParse } from "../shared/postgres-validation.js";
import type { QueryFn } from "../shared/postgres-types.js";
import {
  isJsonObject,
  isPostgresRow,
  type JsonObject,
  type PostgresValue,
} from "../shared/json.js";
import type {
  BillingEventPayloadExport,
  OutboxDeadLetter,
  OutboxDeadLetterListOptions,
  OutboxDeadLetterPage,
  OutboxEvent,
  OutboxRecoveryStore,
  OutboxStats,
  UsageChargeExport,
} from "./ports.js";

type Row = import("../shared/json.js").PostgresRow;

const textSchema = z.string().min(1);
const timestampSchema = z
  .union([
    z.date().refine((value) => !Number.isNaN(value.getTime())),
    z.string().refine((value) => {
      try {
        utcTimestamp(value);
        return true;
      } catch {
        return false;
      }
    }),
  ])
  .transform((value) => (value instanceof Date ? value.toISOString() : utcTimestamp(value)));
const nonnegativeIntegerSchema = z
  .union([z.number(), z.string().regex(/^\d+$/u)])
  .transform(Number)
  .pipe(z.number().int().nonnegative().max(Number.MAX_SAFE_INTEGER));
const positiveBigintTextSchema = z.string().regex(/^[1-9]\d*$/u);
const persistedDiagnosticSummarySchema = z
  .string()
  .regex(/^[A-Za-z][A-Za-z0-9_.-]{0,127}:[A-Za-z][A-Za-z0-9_.-]{0,127}$/u);
const outboxDeadLetterListOptionsSchema = z
  .object({
    limit: z.number().finite().int().min(1).max(100).default(100),
    cursor: z
      .object({
        createdAt: timestampSchema,
        eventId: positiveBigintTextSchema
          .max(19)
          .refine((id) => id.length < 19 || id <= "9223372036854775807"),
      })
      .strict()
      .nullable()
      .default(null),
  })
  .strict();

function asRow(value: PostgresValue | undefined, context: string): Row {
  if (value === undefined || !isPostgresRow(value)) {
    throw new Error(`${context}: expected a PostgreSQL object row`);
  }
  return value;
}

function requiredString(row: Row, key: string, context: string): string {
  return safeParse(textSchema, row[key], `${context}.${key}`);
}

function optionalString(row: Row, key: string, context: string): string | null {
  const value = row[key];
  return value === null || value === undefined
    ? null
    : safeParse(textSchema, value, `${context}.${key}`);
}

function requiredTimestamp(row: Row, key: string, context: string): string {
  return safeParse(timestampSchema, row[key], `${context}.${key}`);
}

function optionalTimestamp(row: Row, key: string, context: string): string | null {
  const value = row[key];
  return value === null || value === undefined
    ? null
    : safeParse(timestampSchema, value, `${context}.${key}`);
}

function jsonObject(value: PostgresValue | undefined, context: string): JsonObject {
  if (value === undefined || !isJsonObject(value)) {
    throw new Error(`${context}: expected a JSON object`);
  }
  return value;
}

function nonnegativeInteger(row: Row, key: string, context: string): number {
  return safeParse(nonnegativeIntegerSchema, row[key], `${context}.${key}`);
}

function scalarBoolean(rows: readonly Row[]): boolean {
  if (rows.length !== 1) {
    throw new Error(`PostgreSQL boolean RPC returned ${rows.length} rows; expected one`);
  }
  const values = Object.values(asRow(rows[0], "PostgreSQL boolean RPC"));
  if (values.length !== 1) {
    throw new Error("PostgreSQL boolean RPC returned an invalid result envelope");
  }
  return safeParse(z.boolean(), values[0], "PostgreSQL boolean RPC result");
}

export class PostgresStorageRepository implements OutboxRecoveryStore {
  private readonly tenantId: string;

  constructor(
    private readonly query: QueryFn,
    tenantId: string,
  ) {
    this.tenantId = normalizeTenantId(tenantId);
  }

  private assertEventTenant(event: OutboxEvent): void {
    if (event.tenantId !== this.tenantId) {
      throw new Error("Outbox event tenant does not match repository tenant");
    }
  }

  async claim(
    topics: readonly string[],
    limit: number,
    leaseSeconds: number,
  ): Promise<OutboxEvent[]> {
    const rows = await this.query(
      "SELECT claimed.*, jsonb_build_object('measures', (claimed.payload->'measures')::text, 'dimensions', (claimed.payload->'dimensions')::text, 'metadata', (claimed.payload->'metadata')::text, 'pricing_snapshot', (claimed.payload->'pricing_snapshot')::text) AS payload_raw, (claimed.payload->'envelope')::text AS envelope_raw, claimed.created_at::text AS created_at FROM bursar.claim_tenant_outbox_events($1::uuid, $2::integer, $3::integer, $4::text[]) AS claimed",
      [this.tenantId, limit, leaseSeconds, [...topics]],
    );
    return rows.map((raw) => {
      const row = asRow(raw, "claim_tenant_outbox_events");
      const event: OutboxEvent = {
        eventId: requiredString(row, "event_id", "outbox event"),
        tenantId: requiredString(row, "tenant_id", "outbox event"),
        topic: requiredString(row, "topic", "outbox event"),
        aggregateType: requiredString(row, "aggregate_type", "outbox event"),
        aggregateId: requiredString(row, "aggregate_id", "outbox event"),
        payloadVersion: nonnegativeInteger(row, "payload_version", "outbox event"),
        payload: jsonObject(row.payload, "outbox event.payload"),
        claimToken: requiredString(row, "claim_token", "outbox event"),
        attemptCount: nonnegativeInteger(row, "attempt_count", "outbox event"),
        createdAt: requiredTimestamp(row, "created_at", "outbox event"),
      };
      const exact = rawUsageJson(row.payload_raw);
      if (exact) event.rawUsage = exact;
      if (typeof row.envelope_raw === "string") event.rawEnvelope = row.envelope_raw;
      return event;
    });
  }

  async renew(event: OutboxEvent, leaseSeconds: number): Promise<boolean> {
    this.assertEventTenant(event);
    return scalarBoolean(
      await this.query(
        "SELECT bursar.renew_tenant_outbox_claim($1::uuid, $2::bigint, $3::uuid, $4::integer)",
        [this.tenantId, event.eventId, event.claimToken, leaseSeconds],
      ),
    );
  }

  async complete(event: OutboxEvent): Promise<boolean> {
    this.assertEventTenant(event);
    return scalarBoolean(
      await this.query(
        "SELECT bursar.complete_tenant_outbox_event($1::uuid, $2::bigint, $3::uuid)",
        [this.tenantId, event.eventId, event.claimToken],
      ),
    );
  }

  async fail(
    event: OutboxEvent,
    error: string,
    retryDelaySeconds: number,
    attemptLimit: number,
  ): Promise<boolean> {
    this.assertEventTenant(event);
    return scalarBoolean(
      await this.query(
        "SELECT bursar.fail_tenant_outbox_event($1::uuid, $2::bigint, $3::uuid, $4::text, $5::integer, $6::integer)",
        [
          this.tenantId,
          event.eventId,
          event.claimToken,
          safeParse(persistedDiagnosticSummarySchema, error, "outbox failure summary"),
          retryDelaySeconds,
          attemptLimit,
        ],
      ),
    );
  }

  async stats(): Promise<OutboxStats> {
    const rows = await this.query(
      `SELECT pending_count, processing_count, delivered_count, dead_letter_count,
              oldest_pending_at::text AS oldest_pending_at
       FROM bursar.outbox_stats
       WHERE tenant_id = (SELECT bursar.require_outbox_tenant($1::uuid))`,
      [this.tenantId],
    );
    if (rows.length !== 1) {
      throw new Error(`outbox_stats returned ${rows.length} rows; expected one`);
    }
    const row = asRow(rows[0], "outbox_stats");
    return {
      pendingCount: nonnegativeInteger(row, "pending_count", "outbox stats"),
      processingCount: nonnegativeInteger(row, "processing_count", "outbox stats"),
      deliveredCount: nonnegativeInteger(row, "delivered_count", "outbox stats"),
      deadLetterCount: nonnegativeInteger(row, "dead_letter_count", "outbox stats"),
      oldestPendingAt: optionalTimestamp(row, "oldest_pending_at", "outbox stats"),
    };
  }

  async listDeadLetters(options: OutboxDeadLetterListOptions = {}): Promise<OutboxDeadLetterPage> {
    const parsed = outboxDeadLetterListOptionsSchema.parse(options);
    const rows = await this.query(
      `SELECT id AS event_id, tenant_id, topic, aggregate_type, aggregate_id, payload_version,
              attempt_count, last_error, created_at::text AS created_at, updated_at::text AS updated_at
       FROM bursar.event_outbox AS dead
       WHERE tenant_id = (SELECT bursar.require_outbox_tenant($1::uuid))
         AND status = 'dead_letter'
         AND (dead.created_at, dead.id) > ($2::timestamptz, $3::bigint)
       ORDER BY dead.created_at, dead.id
       LIMIT $4::integer + 1`,
      [
        this.tenantId,
        parsed.cursor?.createdAt ?? "-infinity",
        parsed.cursor?.eventId ?? 0,
        parsed.limit,
      ],
    );
    const deadLetters: OutboxDeadLetter[] = rows.map((raw) => {
      const row = asRow(raw, "event_outbox");
      return {
        eventId: safeParse(positiveBigintTextSchema, row.event_id, "outbox dead letter.event_id"),
        tenantId: requiredString(row, "tenant_id", "outbox dead letter"),
        topic: requiredString(row, "topic", "outbox dead letter"),
        aggregateType: requiredString(row, "aggregate_type", "outbox dead letter"),
        aggregateId: requiredString(row, "aggregate_id", "outbox dead letter"),
        payloadVersion: nonnegativeInteger(row, "payload_version", "outbox dead letter"),
        attemptCount: nonnegativeInteger(row, "attempt_count", "outbox dead letter"),
        lastError: optionalString(row, "last_error", "outbox dead letter"),
        createdAt: requiredTimestamp(row, "created_at", "outbox dead letter"),
        updatedAt: requiredTimestamp(row, "updated_at", "outbox dead letter"),
      };
    });
    const hasMore = deadLetters.length > parsed.limit;
    const items = hasMore ? deadLetters.slice(0, parsed.limit) : deadLetters;
    const last = items.at(-1);
    return {
      items,
      nextCursor: hasMore && last ? { createdAt: last.createdAt, eventId: last.eventId } : null,
    };
  }

  async requeue(eventId: string): Promise<boolean> {
    const normalizedEventId = safeParse(
      positiveBigintTextSchema,
      eventId,
      "outbox dead letter eventId",
    );
    return scalarBoolean(
      await this.query("SELECT bursar.requeue_outbox_dead_letter($1::uuid, $2::bigint)", [
        this.tenantId,
        normalizedEventId,
      ]),
    );
  }

  async getUsageCharge(chargeId: string): Promise<UsageChargeExport | null> {
    const rows = await this.query(
      "SELECT payload, jsonb_build_object('measures', (payload->'measures')::text, 'dimensions', (payload->'dimensions')::text, 'metadata', (payload->'metadata')::text, 'pricing_snapshot', (payload->'pricing_snapshot')::text) AS payload_raw FROM (SELECT bursar.export_usage_charge($1::uuid) AS payload) AS result",
      [chargeId],
    );
    const value = rows.length > 0 ? asRow(rows[0], "export_usage_charge").payload : null;
    if (value === null || value === undefined) return null;
    const row = asRow(value, "export_usage_charge payload");
    if (row.payload_available !== true) {
      throw new Error(`Usage charge ${chargeId} payload expired before export`);
    }
    const usage: UsageChargeExport = {
      tenantId: requiredString(row, "tenant_id", "usage charge export"),
      chargeId: requiredString(row, "charge_id", "usage charge export"),
      accountId: requiredString(row, "account_id", "usage charge export"),
      subjectId: requiredString(row, "subject_id", "usage charge export"),
      operation: requiredString(row, "operation", "usage charge export"),
      feature: optionalString(row, "feature", "usage charge export"),
      model: optionalString(row, "model", "usage charge export"),
      region: optionalString(row, "region", "usage charge export"),
      measures: jsonObject(row.measures, "usage charge export.measures"),
      dimensions: jsonObject(row.dimensions, "usage charge export.dimensions"),
      metadata: jsonObject(row.metadata, "usage charge export.metadata"),
      requested: requiredString(row, "requested", "usage charge export"),
      charged: requiredString(row, "charged", "usage charge export"),
      allowanceRequested: requiredString(row, "allowance_requested", "usage charge export"),
      allowanceCovered: requiredString(row, "allowance_covered", "usage charge export"),
      billingDisposition: safeParse(
        z.enum(["billable", "record_only"]),
        row.billing_disposition,
        "usage charge export.billing_disposition",
      ),
      catalogRevisionId: optionalString(row, "catalog_revision_id", "usage charge export"),
      planId: optionalString(row, "plan_id", "usage charge export"),
      rateCardKey: optionalString(row, "rate_card_key", "usage charge export"),
      pricingSnapshot: jsonObject(row.pricing_snapshot, "usage charge export.pricing_snapshot"),
      ledgerEntryId: optionalString(row, "ledger_entry_id", "usage charge export"),
      correctionOfChargeId: optionalString(row, "correction_of_charge_id", "usage charge export"),
      idempotencyKey: requiredString(row, "idempotency_key", "usage charge export"),
      requestDigest: requiredString(row, "request_digest", "usage charge export"),
      eventAt: requiredTimestamp(row, "event_at", "usage charge export"),
      createdAt: requiredTimestamp(row, "created_at", "usage charge export"),
    };
    const exact = rawUsageJson(rows[0]?.payload_raw);
    if (exact) usage.rawJson = exact;
    return usage;
  }

  async getBillingEventPayload(eventId: string): Promise<BillingEventPayloadExport | null> {
    const rows = await this.query(
      "SELECT payload, (payload->'envelope')::text AS envelope_raw FROM (SELECT bursar.export_billing_event_payload($1::uuid) AS payload) AS result",
      [eventId],
    );
    const value = rows.length > 0 ? asRow(rows[0], "export_billing_event_payload").payload : null;
    if (value === null || value === undefined) return null;
    const row = asRow(value, "export_billing_event_payload payload");
    const result: BillingEventPayloadExport = {
      tenantId: requiredString(row, "tenant_id", "billing payload export"),
      eventId: requiredString(row, "event_id", "billing payload export"),
      provider: requiredString(row, "provider", "billing payload export"),
      providerEnvironment: requiredString(row, "provider_environment", "billing payload export"),
      providerEventId: requiredString(row, "provider_event_id", "billing payload export"),
      eventType: requiredString(row, "event_type", "billing payload export"),
      status: requiredString(row, "status", "billing payload export"),
      receivedAt: requiredTimestamp(row, "received_at", "billing payload export"),
      completedAt: optionalTimestamp(row, "completed_at", "billing payload export"),
      envelope:
        row.envelope === null || row.envelope === undefined
          ? null
          : jsonObject(row.envelope, "billing payload export.envelope"),
      objectKey: optionalString(row, "object_key", "billing payload export"),
      objectVersion: optionalString(row, "object_version", "billing payload export"),
      archivedAt: optionalTimestamp(row, "archived_at", "billing payload export"),
    };
    const rawEnvelope = rows[0]?.envelope_raw;
    if (typeof rawEnvelope === "string" && result.envelope !== null)
      result.rawEnvelope = rawEnvelope;
    return result;
  }

  async archiveBillingEventPayload(
    eventId: string,
    objectKey: string,
    objectVersion: string | null,
  ): Promise<boolean> {
    return scalarBoolean(
      await this.query(
        "SELECT bursar.archive_billing_event_payload($1::uuid, $2::text, $3::text)",
        [eventId, objectKey, objectVersion],
      ),
    );
  }
}

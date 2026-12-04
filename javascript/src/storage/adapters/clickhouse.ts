import type { Decimal } from "decimal.js";
import { PricingDecimal } from "../../pricing-decimal.js";
import { z } from "zod";
import type {
  AggregateStats,
  DailySpendRow,
  SpendByModelRow,
  SpendByUserRow,
  TopUserRow,
  UsageAnalyticsStore,
  UsageCharge,
  UsageChargePage,
  ListUsageChargesOptions,
  UsageChargeStore,
} from "../../credits/types/index.js";
import type { UsageChargeExport, UsageEventSink } from "../ports.js";
import { normalizeTenantId } from "../../shared/postgres-client.js";
import { utcTimestamp } from "../../shared/timestamp.js";
import type { JsonObject } from "../../shared/json.js";

export interface ClickHouseQueryResult {
  json<T>(): Promise<T>;
}

type ClickHouseValue = string | number | boolean | null | undefined | Decimal | JsonObject | Date;

export interface ClickHouseRow {
  [key: string]: ClickHouseValue;
}

/**
 * Structural subset of `@clickhouse/client`. Users without ClickHouse do not
 * need to install that package.
 */
export interface ClickHouseClient {
  command(options: { query: string }): Promise<object | void>;
  insert(options: {
    table: string;
    values: ClickHouseRow[];
    format: "JSONEachRow";
  }): Promise<object | void>;
  query(options: {
    query: string;
    query_params?: ClickHouseRow;
    format: "JSONEachRow";
  }): Promise<ClickHouseQueryResult>;
}

export interface ClickHouseUsageStoreOptions {
  client: ClickHouseClient;
  tenantId: string;
  table?: string;
  /** Create the usage projection table on first use. Defaults to false. */
  createTable?: boolean;
  /** TTL used only by SDK-generated DDL when createTable/initializeSchema is used. */
  retentionDays?: number | null;
}

interface ClickHouseSchemaRow {
  name: string;
  type: string;
  engine: string;
  engine_full: string;
  sorting_key: string;
}

const EXPECTED_SCHEMA_COLUMNS = {
  tenant_id: ["UUID"],
  outbox_event_id: ["UInt64"],
  charge_id: ["UUID"],
  account_id: ["UUID"],
  subject_id: ["UUID"],
  operation: ["String", "LowCardinality(String)"],
  feature: ["Nullable(String)", "LowCardinality(Nullable(String))"],
  model: ["Nullable(String)", "LowCardinality(Nullable(String))"],
  region: ["Nullable(String)", "LowCardinality(Nullable(String))"],
  measures: ["String"],
  dimensions: ["String"],
  metadata: ["String"],
  requested: ["Decimal(20,6)"],
  charged: ["Decimal(20,6)"],
  allowance_requested: ["Decimal(20,6)"],
  allowance_covered: ["Decimal(20,6)"],
  billing_disposition: ["String", "LowCardinality(String)"],
  catalog_revision_id: ["Nullable(UUID)"],
  plan_id: ["Nullable(UUID)"],
  rate_card_key: ["Nullable(String)"],
  pricing_snapshot: ["String"],
  ledger_entry_id: ["Nullable(UUID)"],
  correction_of_charge_id: ["Nullable(UUID)"],
  idempotency_key: ["String"],
  request_digest: ["String"],
  event_at: ["DateTime64(6,'UTC')"],
  created_at: ["DateTime64(6,'UTC')"],
} satisfies Readonly<Record<string, readonly string[]>>;

interface SpendRow {
  key: string;
  total_spend: string | number;
  entry_count: string | number;
}

interface TotalRow {
  total_spend: string | number;
  active_users: string | number;
}

function validateRange(start: Date, end: Date): void {
  if (
    !(start instanceof Date) ||
    !(end instanceof Date) ||
    Number.isNaN(start.getTime()) ||
    Number.isNaN(end.getTime()) ||
    end <= start
  ) {
    throw new RangeError("analytics requires end after start");
  }
}

function validateTableName(table: string): string {
  if (!/^[a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)?$/.test(table)) {
    throw new TypeError("ClickHouse table must be an identifier or database.identifier");
  }
  return table;
}

function quoteTable(table: string): string {
  return table
    .split(".")
    .map((part) => `"${part}"`)
    .join(".");
}

function clickHouseDate(value: string): string {
  try {
    const normalized = utcTimestamp(value).replace("T", " ").replace("Z", "");
    const [seconds, fraction = ""] = normalized.split(".");
    return `${seconds}.${fraction.padEnd(6, "0")}`;
  } catch {
    throw new Error(`Invalid usage timestamp: ${value}`);
  }
}

function readClickHouseDate(value: string): string {
  // DateTime64 columns are declared as UTC, but ClickHouse's toString()
  // returns no timezone suffix. Parsing that string with Date would apply the
  // host timezone and would also discard the cursor's microsecond precision.
  const normalized = value.replace(" ", "T");
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?$/.test(normalized)) {
    throw new Error(`Invalid ClickHouse timestamp: ${value}`);
  }
  if (Number.isNaN(Date.parse(`${normalized}Z`))) {
    throw new Error(`Invalid ClickHouse timestamp: ${value}`);
  }
  return `${normalized}Z`;
}

function normalizeClickHouseType(value: string): string {
  return value.replace(/\s+/g, "");
}

function normalizeOutboxEventId(value: string): string {
  if (!/^(?:0|[1-9]\d*)$/.test(value)) {
    throw new TypeError("ClickHouse outboxEventId must be an unsigned integer string");
  }
  const parsed = BigInt(value);
  if (parsed > 18_446_744_073_709_551_615n) {
    throw new RangeError("ClickHouse outboxEventId exceeds UInt64");
  }
  return parsed.toString();
}

/**
 * Idempotent ClickHouse usage projection plus the analytics read port.
 *
 * `ReplacingMergeTree` and `FINAL` make replay after a worker crash safe.
 */
export class ClickHouseUsageStore implements UsageEventSink, UsageAnalyticsStore, UsageChargeStore {
  private readonly client: ClickHouseClient;
  private readonly tenantId: string;
  private readonly table: string;
  private readonly quotedTable: string;
  private readonly createTable: boolean;
  private readonly retentionDays: number | null;
  private initializePromise: Promise<void> | null = null;

  constructor(options: ClickHouseUsageStoreOptions) {
    this.client = options.client;
    this.tenantId = normalizeTenantId(options.tenantId);
    this.table = validateTableName(options.table ?? "bursar_usage_events");
    this.quotedTable = quoteTable(this.table);
    this.createTable = options.createTable ?? false;
    this.retentionDays = options.retentionDays ?? null;
    if (
      this.retentionDays !== null &&
      (!Number.isInteger(this.retentionDays) ||
        this.retentionDays < 1 ||
        this.retentionDays > 36_500)
    ) {
      throw new RangeError("ClickHouse retentionDays must be between 1 and 36500");
    }
  }

  initialize(): Promise<void> {
    if (!this.createTable) return Promise.resolve();
    return this.initializeSchema();
  }

  /** Explicitly create Bursar's standalone projection schema. */
  initializeSchema(): Promise<void> {
    if (!this.initializePromise) {
      this.initializePromise = this.createProjectionTable().catch((error) => {
        this.initializePromise = null;
        throw error;
      });
    }
    return this.initializePromise;
  }

  async writeUsage(event: UsageChargeExport, outboxEventId: string): Promise<void> {
    await this.writeUsageBatch([[event, outboxEventId]]);
  }

  /** Insert a batch in one ClickHouse request while retaining each outbox identity. */
  async writeUsageBatch(entries: readonly (readonly [UsageChargeExport, string])[]): Promise<void> {
    if (entries.length === 0) return;
    const values = entries.map(([event, outboxEventId]) => this.projectUsage(event, outboxEventId));
    await this.initialize();
    await this.client.insert({
      table: this.table,
      format: "JSONEachRow",
      values,
    });
  }

  /** Validate the existing schema without creating or modifying it. */
  async checkSchemaCompatibility(): Promise<void> {
    const [database = "", tableName] = this.table.includes(".")
      ? this.table.split(".")
      : ["", this.table];
    const result = await this.client.query({
      query: `SELECT
         c.name,
         c.type,
         t.engine,
         t.engine_full,
         t.sorting_key
       FROM system.columns AS c
       INNER JOIN system.tables AS t
         ON t.database = c.database AND t.name = c.table
       WHERE c.database = if(empty({database:String}), currentDatabase(), {database:String})
         AND c.table = {tableName:String}
       ORDER BY c.position`,
      query_params: { database, tableName },
      format: "JSONEachRow",
    });
    const rows = await result.json<ClickHouseSchemaRow[]>();
    if (rows.length === 0) {
      throw new Error(`ClickHouse table ${this.table} does not exist`);
    }

    const actual = new Map(rows.map((row) => [row.name, normalizeClickHouseType(row.type)]));
    const mismatches: string[] = [];
    for (const [name, expectedTypes] of Object.entries(EXPECTED_SCHEMA_COLUMNS)) {
      const actualType = actual.get(name);
      const accepted = expectedTypes.map(normalizeClickHouseType);
      if (actualType === undefined) mismatches.push(`missing ${name}`);
      else if (!accepted.includes(actualType)) {
        mismatches.push(`${name} is ${actualType}, expected ${accepted.join(" or ")}`);
      }
    }

    const schema = rows[0];
    if (!schema?.engine.endsWith("ReplacingMergeTree")) {
      mismatches.push(`engine ${schema?.engine ?? "unknown"} is not a ReplacingMergeTree`);
    } else if (
      !/^(?:Replicated|Shared)?ReplacingMergeTree\(\s*(?:(?:'[^']*'\s*,\s*){2})?outbox_event_id\s*\)/.test(
        schema.engine_full,
      )
    ) {
      mismatches.push("ReplacingMergeTree does not use outbox_event_id as its version column");
    }
    const sortingKey = (schema?.sorting_key ?? "").replace(/[()\s`]/g, "").split(",");
    const expectedKey = ["tenant_id", "event_at", "charge_id"];
    if (
      sortingKey.length !== expectedKey.length ||
      expectedKey.some((key) => !sortingKey.includes(key))
    ) {
      mismatches.push("sorting key must contain exactly tenant_id, event_at, charge_id");
    }
    if (mismatches.length > 0) {
      throw new Error(`ClickHouse table ${this.table} is incompatible: ${mismatches.join("; ")}`);
    }
  }

  async spendByUser(start: Date, end: Date): Promise<SpendByUserRow[]> {
    const rows = await this.spendRows("subject_id", start, end);
    return rows.map((row) => ({
      userId: row.key,
      totalSpend: new PricingDecimal(row.total_spend),
      entryCount: Number(row.entry_count),
    }));
  }

  async spendByModel(start: Date, end: Date): Promise<SpendByModelRow[]> {
    const rows = await this.spendRows("coalesce(model, 'unknown')", start, end);
    return rows.map((row) => ({
      model: row.key,
      totalSpend: new PricingDecimal(row.total_spend),
      entryCount: Number(row.entry_count),
    }));
  }

  async topUsers(limit: number, start: Date, end: Date): Promise<TopUserRow[]> {
    if (!Number.isInteger(limit) || limit < 1 || limit > 10_000) {
      throw new RangeError("topUsers limit must be between 1 and 10000");
    }
    const rows = await this.spendRows("subject_id", start, end, limit);
    return rows.map((row) => ({
      userId: row.key,
      totalSpend: new PricingDecimal(row.total_spend),
    }));
  }

  async dailySpend(start: Date, end: Date): Promise<DailySpendRow[]> {
    validateRange(start, end);
    const rows = await this.queryRows<SpendRow>(
      `SELECT
         formatDateTime(toStartOfDay(event_at), '%F') AS key,
         toString(sum(charged)) AS total_spend,
         toString(count()) AS entry_count
       FROM ${this.quotedTable} FINAL
       WHERE tenant_id = {tenantId:UUID}
         AND billing_disposition = 'billable'
         AND event_at >= parseDateTime64BestEffort({start:String}, 6)
         AND event_at < parseDateTime64BestEffort({end:String}, 6)
       GROUP BY key
       ORDER BY key`,
      this.analyticsParams(start, end),
    );
    return rows.map((row) => ({
      date: row.key,
      totalSpend: new PricingDecimal(row.total_spend),
      entryCount: Number(row.entry_count),
    }));
  }

  async aggregateStats(start: Date, end: Date): Promise<AggregateStats> {
    validateRange(start, end);
    const [totals, models, users] = await Promise.all([
      this.queryRows<TotalRow>(
        `SELECT
           toString(sum(charged)) AS total_spend,
           toString(uniqExact(subject_id)) AS active_users
         FROM ${this.quotedTable} FINAL
         WHERE tenant_id = {tenantId:UUID}
           AND billing_disposition = 'billable'
           AND event_at >= parseDateTime64BestEffort({start:String}, 6)
           AND event_at < parseDateTime64BestEffort({end:String}, 6)`,
        this.analyticsParams(start, end),
      ),
      this.spendRows("coalesce(model, 'unknown')", start, end, 1),
      this.spendRows("subject_id", start, end, 1),
    ]);
    const total = new PricingDecimal(totals[0]?.total_spend ?? 0);
    const days = Math.max(Math.ceil((end.getTime() - start.getTime()) / 86_400_000), 1);
    return {
      totalCreditsConsumed: total,
      activeUsers: Number(totals[0]?.active_users ?? 0),
      avgDailySpend: total.div(days),
      topModel: models[0]?.key ?? null,
      topUser: users[0]?.key ?? null,
    };
  }

  async listUsageCharges(
    userId: string,
    options: ListUsageChargesOptions = {},
  ): Promise<UsageChargePage> {
    if (!userId.trim()) throw new TypeError("userId must not be empty");
    const limit = options.limit ?? 50;
    if (!Number.isInteger(limit) || limit < 1 || limit > 200) {
      throw new RangeError("limit must be between 1 and 200");
    }
    const predicates = ["tenant_id = {tenantId:UUID}", "subject_id = {subjectId:UUID}"];
    const params: ClickHouseRow = { tenantId: this.tenantId, subjectId: userId };
    if (options.fromDate) {
      predicates.push("event_at >= parseDateTime64BestEffort({fromDate:String}, 6)");
      params.fromDate = options.fromDate.toISOString();
    }
    if (options.toDate) {
      predicates.push("event_at < parseDateTime64BestEffort({toDate:String}, 6)");
      params.toDate = options.toDate.toISOString();
    }
    if (options.includeRecordOnly === false) {
      predicates.push("billing_disposition = 'billable'");
    }
    if (options.cursor) {
      predicates.push(
        "(event_at, charge_id) < " +
          "(parseDateTime64BestEffort({cursorEventAt:String}, 6), {cursorUsageId:UUID})",
      );
      params.cursorEventAt = options.cursor.eventAt;
      params.cursorUsageId = options.cursor.usageId;
    }
    const rows = await this.queryRows<UsageRow>(
      `SELECT
         toString(charge_id) AS usage_id,
         toString(account_id) AS account_id,
         operation,
         toString(requested) AS requested,
         toString(charged) AS charged,
         toString(allowance_requested) AS allowance_requested,
         toString(allowance_covered) AS allowance_covered,
         billing_disposition,
         feature,
         model,
         region,
         toString(event_at) AS event_at_text,
         idempotency_key,
         metadata,
         toString(created_at) AS created_at_text
       FROM ${this.quotedTable} FINAL
       WHERE ${predicates.join(" AND ")}
       ORDER BY event_at DESC, charge_id DESC
       LIMIT ${limit + 1}`,
      params,
    );
    const visible = rows.slice(0, limit);
    const items = visible.map((row) => ({
      usageId: row.usage_id,
      accountId: row.account_id,
      operation: row.operation,
      requested: new PricingDecimal(row.requested),
      charged: new PricingDecimal(row.charged),
      allowanceRequested: new PricingDecimal(row.allowance_requested),
      allowanceCovered: new PricingDecimal(row.allowance_covered),
      billingDisposition: row.billing_disposition === "record_only" ? "record_only" : "billable",
      feature: row.feature ?? null,
      model: row.model ?? null,
      region: row.region ?? null,
      eventAt: readClickHouseDate(row.event_at_text),
      idempotencyKey: row.idempotency_key,
      metadata: parseJsonObject(row.metadata),
      createdAt: readClickHouseDate(row.created_at_text),
    })) satisfies UsageCharge[];
    const last = items.at(-1);
    return {
      items,
      nextCursor:
        rows.length > limit && last ? { eventAt: last.eventAt, usageId: last.usageId } : null,
    };
  }

  private async createProjectionTable(): Promise<void> {
    const ttl =
      this.retentionDays === null
        ? ""
        : `\nTTL event_at + toIntervalDay(${this.retentionDays}) DELETE`;
    await this.client.command({
      query: `CREATE TABLE IF NOT EXISTS ${this.quotedTable} (
        tenant_id UUID,
        outbox_event_id UInt64,
        charge_id UUID,
        account_id UUID,
        subject_id UUID,
        operation LowCardinality(String),
        feature Nullable(String),
        model Nullable(String),
        region Nullable(String),
        measures String,
        dimensions String,
        metadata String,
        requested Decimal(20, 6),
        charged Decimal(20, 6),
        allowance_requested Decimal(20, 6),
        allowance_covered Decimal(20, 6),
        billing_disposition LowCardinality(String) DEFAULT 'billable',
        catalog_revision_id Nullable(UUID),
        plan_id Nullable(UUID),
        rate_card_key Nullable(String),
        pricing_snapshot String,
        ledger_entry_id Nullable(UUID),
        correction_of_charge_id Nullable(UUID),
        idempotency_key String,
        request_digest String,
        event_at DateTime64(6, 'UTC'),
        created_at DateTime64(6, 'UTC'),
        ingested_at DateTime64(6, 'UTC') DEFAULT now64(6)
      )
      ENGINE = ReplacingMergeTree(outbox_event_id)
      PARTITION BY toYYYYMM(event_at)
      ORDER BY (tenant_id, event_at, charge_id)${ttl}`,
    });
  }

  private projectUsage(event: UsageChargeExport, outboxEventId: string): ClickHouseRow {
    if (event.tenantId !== this.tenantId) {
      throw new Error("Usage event tenantId does not match ClickHouse store tenantId");
    }
    return {
      tenant_id: event.tenantId,
      outbox_event_id: normalizeOutboxEventId(outboxEventId),
      charge_id: event.chargeId,
      account_id: event.accountId,
      subject_id: event.subjectId,
      operation: event.operation,
      feature: event.feature,
      model: event.model,
      region: event.region,
      measures: event.rawJson?.measures ?? JSON.stringify(event.measures),
      dimensions: event.rawJson?.dimensions ?? JSON.stringify(event.dimensions),
      metadata: event.rawJson?.metadata ?? JSON.stringify(event.metadata),
      requested: event.requested,
      charged: event.charged,
      allowance_requested: event.allowanceRequested,
      allowance_covered: event.allowanceCovered,
      billing_disposition: event.billingDisposition,
      catalog_revision_id: event.catalogRevisionId,
      plan_id: event.planId,
      rate_card_key: event.rateCardKey,
      pricing_snapshot: event.rawJson?.pricing_snapshot ?? JSON.stringify(event.pricingSnapshot),
      ledger_entry_id: event.ledgerEntryId,
      correction_of_charge_id: event.correctionOfChargeId,
      idempotency_key: event.idempotencyKey,
      request_digest: event.requestDigest,
      event_at: clickHouseDate(event.eventAt),
      created_at: clickHouseDate(event.createdAt),
    };
  }

  private async spendRows(
    keyExpression: string,
    start: Date,
    end: Date,
    limit?: number,
  ): Promise<SpendRow[]> {
    validateRange(start, end);
    const limitSql = limit === undefined ? "" : `\nLIMIT ${limit}`;
    return this.queryRows<SpendRow>(
      `SELECT
         toString(${keyExpression}) AS key,
         toString(sum(charged)) AS total_spend,
         toString(count()) AS entry_count
       FROM ${this.quotedTable} FINAL
       WHERE tenant_id = {tenantId:UUID}
         AND billing_disposition = 'billable'
         AND event_at >= parseDateTime64BestEffort({start:String}, 6)
         AND event_at < parseDateTime64BestEffort({end:String}, 6)
       GROUP BY key
       ORDER BY sum(charged) DESC, key${limitSql}`,
      this.analyticsParams(start, end),
    );
  }

  private analyticsParams(start: Date, end: Date): ClickHouseRow {
    return {
      tenantId: this.tenantId,
      start: start.toISOString(),
      end: end.toISOString(),
    };
  }

  private async queryRows<T>(query: string, params: ClickHouseRow): Promise<T[]> {
    await this.initialize();
    const result = await this.client.query({
      query,
      query_params: params,
      format: "JSONEachRow",
    });
    return result.json<T[]>();
  }
}

interface UsageRow {
  usage_id: string;
  account_id: string;
  operation: string;
  requested: string | number;
  charged: string | number;
  allowance_requested: string | number;
  allowance_covered: string | number;
  billing_disposition: string;
  feature: string | null;
  model: string | null;
  region: string | null;
  event_at_text: string;
  idempotency_key: string;
  metadata: string | JsonObject | null;
  created_at_text: string;
}

function parseJsonObject(value: string | JsonObject | null): JsonObject | null {
  if (value === null) return null;
  const serialized = z.string().safeParse(value);
  if (serialized.success) {
    const parsed = z.record(z.string(), z.json()).safeParse(JSON.parse(serialized.data));
    return parsed.success ? parsed.data : null;
  }
  const objectValue = z.record(z.string(), z.json()).safeParse(value);
  return objectValue.success ? objectValue.data : null;
}

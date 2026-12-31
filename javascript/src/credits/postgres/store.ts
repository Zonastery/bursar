import { callerMetadata } from "../rated-wire.js";
import { PricingDecimal } from "../../pricing-decimal.js";
import { Decimal } from "decimal.js";
import { z } from "zod";

import {
  CatalogNotLoadedError,
  ConfigError,
  IdempotencyConflictError,
  InsufficientCreditsError,
  StaleQuoteError,
  StoreClosedError,
  StoreError,
} from "../../errors.js";
import {
  canonicalParsedBursarConfigDict,
  canonicalCatalogRolloutDict,
  loadCatalogRollout,
  loadConfigFromDict,
  validateCatalogRollout,
  type BursarConfigData,
  type CatalogRollout,
} from "../../config.js";
import {
  PostgresClient,
  normalizeTenantId,
  type PostgresConnectionOptions,
  type PostgresPool,
  type PostgresPoolConstructor,
} from "../../shared/postgres-client.js";
import { normalizeProviderEnvironment } from "../../providers/environment.js";
import type { JsonObject, PostgresParams, PostgresValue } from "../../shared/json.js";
import type {
  AccountCreatedInput,
  AccountCreatedResult,
  AddCreditsResult,
  AddTeamMemberResult,
  AggregateStats,
  AllowanceResult,
  AvailableResult,
  BalanceResult,
  CheckFeatureResult,
  CreditMetadata,
  CreateTeamResult,
  DailySpendRow,
  DeductionResult,
  DeductWithAllowanceOptions,
  ExecuteGrantProgramRequest,
  GrantProgramAwardResult,
  GetUserPlanResult,
  LeaseResult,
  LeasePricingContext,
  ListLedgerEntriesOptions,
  ListUsageChargesOptions,
  ListQuotaEventsOptions,
  ListUsageEntriesOptions,
  PlanMigrationBatchResult,
  PlanMigrationStartResult,
  QuotaEvent,
  QuotaState,
  LedgerPage,
  UsageChargePage,
  UsageChargeReversal,
  UsageRecordResult,
  CatalogRevisionSummary,
  CatalogRevision,
  RefundResult,
  RevokeCreditsResult,
  ReleaseResult,
  SetUserPlanResult,
  SpendByModelRow,
  SpendByUserRow,
  SweepResult,
  TeamBalanceResult,
  TeamDeductionResult,
  TeamMember,
  TeamRole,
  BucketBalance,
  BucketBalancesResult,
  TopUserRow,
  UnsetUserPlanResult,
  LedgerEntry,
} from "../types/index.js";
import { requireStableKey } from "../../shared/idempotency.js";
import type {
  AddCreditsOptions,
  RefundCreditsOptions,
  ReverseUsageChargeOptions,
} from "../service-types.js";
import { CreditStore } from "../store.js";
import type {
  CreateLeaseOptions,
  CreateTeamOptions,
  DeductTeamStoreOptions,
  SettleLeaseOptions,
} from "../store.js";
import {
  BalanceRepository,
  type AvailableRow,
  type GrantProgramAwardRow,
} from "./repositories/balance.js";
import { DeductionRepository, type DeductionRow } from "./repositories/deduction.js";
import { LeaseRepository, type LeaseRow } from "./repositories/lease.js";
import type { CallProc } from "../../shared/postgres-types.js";
import { CatalogRepository } from "./repositories/catalog.js";
import { PlanRepository } from "./repositories/plan.js";
import { AnalyticsRepository } from "./repositories/analytics.js";
import { TeamRepository } from "./repositories/team.js";
import { BucketRepository } from "./repositories/bucket.js";
import {
  ZERO,
  decimalParameter as decParam,
  decimalRecord as decRecord,
  decimalValue as dec,
  mapLedgerEntry,
  mapUsageCharge,
  normalizeCatalogRevision,
} from "./value-mappers.js";

const DEFAULT_LEASE_TTL_SECONDS = 600;
const DEFAULT_PAGE_SIZE = 50;
const MAX_PAGE_SIZE = 200;

const OperationReceiptRowSchema = z.object({
  kind: z.enum(["charge", "lease"]),
  receipt_id: z.string(),
  operation: z.string(),
  requested: z.string(),
  charged: z.string().nullable(),
  allowance_amount: z.string(),
  status: z.string(),
  expires_at: z.union([z.string(), z.date()]).nullable(),
  ledger_entry_id: z.string().nullable(),
  usage_charge_id: z.string().nullable(),
});

function validateAnalyticsRange(start: Date, end: Date): void {
  if (!(start instanceof Date) || !(end instanceof Date) || !(end > start)) {
    throw new RangeError("analytics requires end after start");
  }
}

function requireText(value: PostgresValue | undefined, context: string): string {
  const parsed = z.string().min(1).safeParse(value);
  if (!parsed.success) {
    throw new StoreError(`${context} returned a missing or invalid identifier`);
  }
  return parsed.data;
}

function usageParams(
  userId: string,
  operation: string,
  amount: Decimal,
  options: DeductWithAllowanceOptions,
) {
  return {
    userId,
    operation,
    idempotencyKey: requireStableKey(options?.idempotencyKey),
    amount: decParam(amount),
    feature: options.feature ?? null,
    model: options.model ?? null,
    region: options.region ?? null,
    measures: JSON.stringify(options.measures ?? {}),
    dimensions: JSON.stringify(options.dimensions ?? {}),
    metadata: JSON.stringify(options.metadata ?? {}),
    expectedPlanId: options.expectedPricing?.planId ?? null,
    expectedRevisionNo: options.expectedPricing?.catalogVersion ?? null,
  };
}

function mapDeduction(row: DeductionRow, userId: string, procedure: string): DeductionResult {
  if (row.error !== null) {
    return {
      entryId: null,
      usageChargeId: row.charge_id != null ? String(row.charge_id) : null,
      userId,
      amount: dec(row.amount),
      allowanceConsumed: dec(row.allowance_consumed),
      balanceAfter: row.balance_after == null ? null : dec(row.balance_after),
      idempotent: false,
      error: row.error,
      bucketBreakdown: null,
    };
  }
  return {
    entryId: row.entry_id == null ? null : requireText(row.entry_id, procedure),
    usageChargeId: requireText(row.charge_id, procedure),
    userId,
    amount: dec(row.amount),
    allowanceConsumed: dec(row.allowance_consumed),
    balanceAfter: dec(row.balance_after),
    idempotent: row.idempotent,
    error: null,
    bucketBreakdown: decRecord(row.bucket_breakdown),
  };
}

async function mapLease(
  row: LeaseRow,
  callproc: CallProc,
  procedure: string,
  requestedMode: LeaseResult["billingMode"] = "strict",
): Promise<LeaseResult> {
  const userId = row.user_id;
  // Rejected mutations may return before the account is locked.
  const availability =
    row.available === null
      ? mapAvailable(userId, await new BalanceRepository(callproc).getAvailable(userId))
      : { available: dec(row.available), reserved: dec(row.reserved_total) };
  if (row.error !== null) {
    return {
      leaseId: null,
      userId,
      amount: null,
      available: availability.available,
      reservedTotal: availability.reserved,
      minimumBalance: null,
      billingMode: requestedMode,
      expiresAt: null,
      error: row.error,
    };
  }
  const minimumBalance = dec(row.minimum_balance);
  return {
    leaseId: requireText(row.lease_id, procedure),
    userId,
    amount: dec(row.amount),
    available: availability.available,
    reservedTotal: availability.reserved,
    minimumBalance,
    billingMode: minimumBalance.lt(0) ? "overdraft" : "strict",
    expiresAt: requireText(row.expires_at, procedure),
    error: null,
  };
}

function mapAvailable(userId: string, row: AvailableRow | null): AvailableResult {
  if (row === null) return { userId, balance: ZERO, reserved: ZERO, available: ZERO };
  return {
    userId,
    balance: dec(row.balance),
    reserved: dec(row.reserved),
    available: dec(row.available),
  };
}

export type PgPool = PostgresPool;
export type PgPoolConstructor = PostgresPoolConstructor;

/** Construction options for the PostgreSQL credit store. */
export interface PostgresStoreOptions extends PostgresConnectionOptions {
  /** PostgreSQL connection string or an application-owned pool. */
  postgres: string | PgPool;
  /** Tenant UUID bound to every store transaction. */
  tenantId: string;
  /** Explicit financial namespace for catalog provider references. */
  providerEnvironment: NonNullable<PostgresConnectionOptions["providerEnvironment"]>;
  /** Injectable `pg.Pool` constructor for custom runtimes and tests. */
  poolConstructor?: PgPoolConstructor;
  usageBackend?: "postgres" | "clickhouse";
}

function mapStaleQuote(error: unknown): never {
  if (error instanceof StoreError && error.details?.sqlState === "PZ003") {
    throw new StaleQuoteError("Pricing changed before admission", {
      cause: error,
    });
  }
  throw error;
}

export class PostgresStore extends CreditStore {
  async reverseUsageCharge(
    userId: string,
    chargeId: string,
    options: ReverseUsageChargeOptions,
  ): Promise<UsageChargeReversal> {
    const rows = await this.callproc("reverse_usage_charge", [
      userId,
      chargeId,
      requireStableKey(options.idempotencyKey),
      options.reason ?? null,
      JSON.stringify(callerMetadata(options.metadata)),
    ]);
    const parsed = z
      .object({
        reversal_id: z.string().nullable(),
        refund_entry_id: z.string().nullable(),
        refunded_amount: z.string().nullable(),
        allowance_restored: z.string().nullable(),
        replayed: z.boolean(),
        error_code: z.string().nullable(),
      })
      .safeParse(rows[0]);
    if (rows.length !== 1 || !parsed.success)
      throw new StoreError("reverse_usage_charge returned a malformed result");
    const row = parsed.data;
    return {
      reversalId: row.reversal_id,
      refundEntryId: row.refund_entry_id,
      refundedAmount: row.refunded_amount === null ? null : dec(row.refunded_amount),
      allowanceRestored: row.allowance_restored === null ? null : dec(row.allowance_restored),
      replayed: row.replayed,
      errorCode: row.error_code,
    };
  }
  async getOperationReceipt(userId: string, key: string, kind: "charge" | "lease") {
    if (kind !== "charge" && kind !== "lease") throw new TypeError("kind must be charge or lease");
    const rows = await this.callproc("get_operation_receipt", [
      userId,
      requireStableKey(key),
      kind,
    ]);
    if (rows.length === 0) return null;
    const parsed = OperationReceiptRowSchema.safeParse(rows[0]);
    if (rows.length !== 1 || !parsed.success || parsed.data.kind !== kind) {
      throw new StoreError("get_operation_receipt returned a malformed result");
    }
    const row = parsed.data;
    return {
      kind: row.kind,
      receiptId: row.receipt_id,
      operation: row.operation,
      requested: dec(row.requested),
      charged: row.charged === null ? null : dec(row.charged),
      allowanceAmount: dec(row.allowance_amount),
      status: row.status,
      expiresAt: row.expires_at instanceof Date ? row.expires_at.toISOString() : row.expires_at,
      ledgerEntryId: row.ledger_entry_id,
      usageChargeId: row.usage_charge_id,
    };
  }
  async cancelMissingCharge(userId: string, key: string): Promise<"recorded" | "cancelled"> {
    const rows = await this.callproc("cancel_missing_charge", [userId, requireStableKey(key)]);
    const parsed = z
      .object({ cancel_missing_charge: z.enum(["recorded", "cancelled"]) })
      .strict()
      .safeParse(rows[0]);
    if (rows.length !== 1 || !parsed.success) {
      throw new StoreError("cancel_missing_charge returned a malformed result");
    }
    return parsed.data.cancel_missing_charge;
  }
  readonly tenantId: string;
  readonly providerEnvironment: NonNullable<PostgresConnectionOptions["providerEnvironment"]>;
  private readonly postgres: PostgresClient;

  private readonly balanceRepo: BalanceRepository;
  private readonly deductionRepo: DeductionRepository;
  private readonly leaseRepo: LeaseRepository;
  private readonly catalogRepo: CatalogRepository;
  private readonly planRepo: PlanRepository;
  private readonly analyticsRepo: AnalyticsRepository;
  private readonly teamRepo: TeamRepository;
  private readonly bucketRepo: BucketRepository;

  constructor(options: PostgresStoreOptions) {
    super();
    if (!z.object({}).safeParse(options).success) {
      throw new TypeError("PostgresStore options are required");
    }
    if (options.poolConstructor !== undefined && !z.string().safeParse(options.postgres).success) {
      throw new TypeError("poolConstructor cannot be used with an existing PostgreSQL pool");
    }
    this.tenantId = normalizeTenantId(options.tenantId);
    this.providerEnvironment = normalizeProviderEnvironment(options.providerEnvironment);
    this.postgres = new PostgresClient(options.postgres, {
      tenantId: this.tenantId,
      providerEnvironment: this.providerEnvironment,
      usageBackend: options.usageBackend,
      poolConstructor: options.poolConstructor,
      connectionTimeoutMs: options.connectionTimeoutMs,
      statementTimeoutMs: options.statementTimeoutMs,
      idleTransactionTimeoutMs: options.idleTransactionTimeoutMs,
      idleTimeoutMs: options.idleTimeoutMs,
      maxConnections: options.maxConnections,
      applicationName: options.applicationName,
      onPoolError: options.onPoolError,
      instrumentation: options.instrumentation,
      closedError: () => new StoreClosedError("Credit store has been closed"),
    });
    const callproc = this.callproc.bind(this);
    this.balanceRepo = new BalanceRepository(callproc);
    this.deductionRepo = new DeductionRepository(callproc);
    this.leaseRepo = new LeaseRepository(callproc);
    this.catalogRepo = new CatalogRepository(callproc, this.postgres.query);
    this.planRepo = new PlanRepository(callproc);
    this.analyticsRepo = new AnalyticsRepository(callproc);
    this.teamRepo = new TeamRepository(callproc);
    this.bucketRepo = new BucketRepository(callproc);
  }

  /** Check the same tenant-scoped connection used by financial operations. */
  async checkReachability(): Promise<void> {
    const rows = await this.postgres.query("SELECT 1 AS bursar_reachable");
    if (rows.length !== 1 || rows[0]?.bursar_reachable !== 1) {
      throw new Error("PostgreSQL reachability check returned an invalid result");
    }
  }

  /** Check startup settings in one tenant-bound statement. */
  async checkRuntimeConfiguration(
    expected: "postgres" | "clickhouse",
    tenantSlug: string | null,
  ): Promise<void> {
    if (tenantSlug === null) {
      await this.postgres.query("SELECT bursar.check_usage_backend($1::text)", [expected]);
      return;
    }
    const rows = await this.postgres.query(
      "SELECT bursar.check_usage_backend($1::text), bursar.tenant_slug_matches($2) AS matches",
      [expected, tenantSlug],
    );
    if (rows.length !== 1 || rows[0]?.matches !== true) {
      throw new ConfigError(`Bursar tenant slug '${tenantSlug}' resolves to a different tenant ID`);
    }
  }

  withUsageBackend<T>(expected: "postgres" | "clickhouse", action: () => Promise<T>): Promise<T> {
    return this.postgres.withUsageBackend(expected, action);
  }

  async close(): Promise<void> {
    await this.postgres.close();
  }

  private static readonly RPC_NAME_RE = /^[a-z_][a-z0-9_]*$/;
  // Cast cursor timestamps to text before pg can truncate their microseconds.
  private static readonly CURSOR_PROJECTIONS = new Map([
    [
      "list_ledger",
      "entry_id, account_id, actor_user_id, amount, entry_type, operation, reference_entry_id, " +
        "idempotency_key, metadata, created_at::text AS created_at",
    ],
    [
      "list_usage_charges",
      "usage_id, account_id, operation, requested, charged, allowance_requested, allowance_covered, " +
        "billing_disposition, feature, model, region, event_at::text AS event_at, " +
        "idempotency_key, metadata, created_at",
    ],
    [
      "list_subject_quota_events",
      "event_id, quota_key, operation_key, measure_key, event_type, threshold_percent, " +
        "idempotency_key, usage_charge_id, created_at::text AS created_at",
    ],
  ]);
  private static readonly SCALAR_RPC_NAMES = new Set([
    "apply_due_plan_assignment_changes",
    "change_team_member",
    "set_plan_revision_pin",
    "start_plan_migration",
    "unassign_plan",
  ]);

  private async callproc(
    name: string,
    params: PostgresParams,
    query = this.postgres.query,
  ): Promise<PostgresValue[]> {
    if (!PostgresStore.RPC_NAME_RE.test(name)) {
      throw new StoreError(`Invalid RPC name: ${name}`);
    }
    const placeholders = params.map((_, i) => `$${i + 1}`).join(", ");
    const sql = `SELECT ${PostgresStore.CURSOR_PROJECTIONS.get(name) ?? "*"} FROM bursar.${name}(${placeholders})`;
    const rows = await query(sql, params);
    if (PostgresStore.SCALAR_RPC_NAMES.has(name) && rows.length === 1) {
      const values = Object.values(rows[0] ?? {});
      if (values.length === 1 && values[0] !== undefined) return values;
    }
    return rows;
  }

  private withRpcTransaction<T>(action: (callproc: CallProc) => Promise<T>): Promise<T> {
    return this.postgres.withTransaction((query) =>
      action((name, params) => this.callproc(name, params, query)),
    );
  }

  async getBalance(userId: string): Promise<BalanceResult> {
    const row = await this.balanceRepo.getBalance(userId);
    if (!row) {
      return { userId, balance: ZERO, lifetimePurchased: ZERO };
    }
    return {
      userId: row.user_id,
      balance: dec(row.balance),
      lifetimePurchased: dec(row.lifetime_purchased),
    };
  }

  async addCredits(
    userId: string,
    amount: Decimal,
    options: AddCreditsOptions,
  ): Promise<AddCreditsResult> {
    const stableKey = requireStableKey(options?.idempotencyKey);
    const metadata = JSON.stringify(callerMetadata(options.metadata));
    const expiresAt = options.expiresAt?.toISOString() ?? null;
    return this.withRpcTransaction(async (callproc) => {
      const repository = new BalanceRepository(callproc);
      const row = await repository.addCredits(
        userId,
        decParam(amount),
        options?.type ?? "adjustment",
        metadata,
        expiresAt,
        options?.bucket ?? null,
        stableKey,
      );
      if (row.error !== null) {
        if (row.error === "idempotency_conflict") {
          throw new IdempotencyConflictError(
            "Idempotency key conflicts with a prior credit posting",
          );
        }
        if (row.error === "insufficient_credits") {
          throw new InsufficientCreditsError("Insufficient credits for this debit");
        }
        throw new StoreError(`post_credit: ${row.error}`);
      }
      return {
        entryId: requireText(row.entry_id, "post_credit"),
        userId: row.user_id,
        amount: dec(row.amount),
        newBalance: dec(row.new_balance),
        lifetimePurchased: dec(row.lifetime_purchased),
        bucket: row.bucket,
        idempotent: row.idempotent,
      };
    });
  }

  async deductWithAllowance(
    userId: string,
    amount: Decimal,
    options: DeductWithAllowanceOptions,
  ): Promise<DeductionResult> {
    const operation =
      options?.operation ??
      z.string().min(1).safeParse(options?.metadata?.operation).data ??
      "usage";
    const params = usageParams(userId, operation, amount, options);
    return this.withRpcTransaction(async (callproc) => {
      const repository = new DeductionRepository(callproc);
      const row = await repository.deductWithAllowance(params).catch(mapStaleQuote);
      return mapDeduction(row, userId, "post_usage");
    });
  }

  async recordUsage(
    userId: string,
    operation: string,
    amount: Decimal,
    options: DeductWithAllowanceOptions,
  ): Promise<UsageRecordResult> {
    const params = usageParams(userId, operation, amount, options);
    return this.withRpcTransaction<UsageRecordResult>(async (callproc) => {
      const repository = new DeductionRepository(callproc);
      const row = await repository.recordUsage(params).catch(mapStaleQuote);
      const requested = dec(row.requested);
      if (row.error_code !== null) {
        return { usageId: null, userId, requested, idempotent: false, error: row.error_code };
      }
      return {
        usageId: requireText(row.charge_id, "post_usage"),
        userId,
        requested,
        idempotent: row.replayed,
        error: null,
      };
    });
  }

  async createLease(
    userId: string,
    amount: Decimal,
    operationType: string,
    options: CreateLeaseOptions,
  ): Promise<LeaseResult> {
    const idempotencyKey = requireStableKey(options?.idempotencyKey);
    return this.withRpcTransaction(async (callproc) => {
      const repository = new LeaseRepository(callproc);
      const row = await repository
        .createLease({
          userId,
          amount: decParam(amount),
          operationType,
          idempotencyKey,
          ttlSeconds: options?.ttlSeconds ?? DEFAULT_LEASE_TTL_SECONDS,
          metadata: JSON.stringify(options?.metadata ?? {}),
          feature: options?.feature ?? null,
          measures: JSON.stringify(options?.measures ?? {}),
          dimensions: JSON.stringify(options?.dimensions ?? {}),
          minimumBalance: options?.floor == null ? null : decParam(options.floor),
          maxConcurrent: options?.maxConcurrent ?? null,
          expectedPlanId: options.expectedPricing?.planId ?? null,
          expectedRevisionNo: options.expectedPricing?.catalogVersion ?? null,
        })
        .catch(mapStaleQuote);

      return mapLease(row, callproc, "create_lease_for_operation", options.billingMode);
    });
  }

  async settleLease(
    userId: string,
    leaseId: string,
    amount: Decimal,
    options?: SettleLeaseOptions,
  ): Promise<DeductionResult> {
    const idempotencyKey =
      options?.idempotencyKey === undefined
        ? `lease:${leaseId}:settle`
        : requireStableKey(options.idempotencyKey);
    return this.withRpcTransaction(async (callproc) => {
      const repository = new LeaseRepository(callproc);
      const row = await repository.settleLease({
        userId,
        leaseId,
        amount: decParam(amount),
        idempotencyKey,
        feature: options?.feature ?? null,
        model: options?.model ?? null,
        region: options?.region ?? null,
        measures: JSON.stringify(options?.measures ?? {}),
        dimensions: JSON.stringify(options?.dimensions ?? {}),
        metadata: JSON.stringify(options?.metadata ?? {}),
      });

      return mapDeduction(row, userId, "settle_lease");
    });
  }

  async getLeasePricingContext(
    userId: string,
    leaseId: string,
  ): Promise<LeasePricingContext | null> {
    const row = await this.leaseRepo.getPricingContext(userId, leaseId);
    if (!row) return null;
    return {
      catalogVersion: row.catalog_revision_no,
      operationType: row.operation,
      planId: row.plan_id ?? null,
      planKey: row.plan_key ?? null,
      rateCard: row.rate_card ?? null,
    };
  }

  async releaseLease(userId: string, leaseId: string): Promise<ReleaseResult> {
    const row = await this.leaseRepo.releaseLease(userId, leaseId);
    return {
      leaseId,
      userId,
      released: row.released,
      reason: row.reason,
    };
  }

  async renewLease(userId: string, leaseId: string, ttlSeconds: number): Promise<LeaseResult> {
    if (!Number.isInteger(ttlSeconds) || ttlSeconds < 1) {
      throw new RangeError("ttlSeconds must be a positive integer");
    }
    return this.withRpcTransaction(async (callproc) => {
      const row = await new LeaseRepository(callproc).renewLease(userId, leaseId, ttlSeconds);
      return mapLease(row, callproc, "change_lease");
    });
  }

  async expireLeases(limit = 100): Promise<number> {
    if (!Number.isInteger(limit) || limit < 1 || limit > 1000) {
      throw new RangeError("lease expiry limit must be an integer between 1 and 1000");
    }
    return this.leaseRepo.expireLeases(limit);
  }

  async getAvailable(userId: string): Promise<AvailableResult> {
    return mapAvailable(userId, await this.balanceRepo.getAvailable(userId));
  }

  async getActiveCatalog(): Promise<CatalogRevision | null> {
    const row = await this.catalogRepo.getActiveCatalog();
    return row === null ? null : normalizeCatalogRevision(row);
  }

  async publishAndActivateCatalog(
    config: BursarConfigData | JsonObject,
    label?: string | null,
    rollout?: CatalogRollout | null,
  ): Promise<string> {
    const parsed = loadConfigFromDict(config, this.providerEnvironment);
    const canonical = canonicalParsedBursarConfigDict(parsed);
    const rolloutDocument = canonicalCatalogRolloutDict(
      validateCatalogRollout(parsed, loadCatalogRollout(rollout ?? {})),
    );
    return this.catalogRepo.publishAndActivateCatalog(canonical, label ?? null, rolloutDocument);
  }

  async publishCatalogDraft(
    config: BursarConfigData | JsonObject,
    label?: string | null,
  ): Promise<string> {
    const canonical = canonicalParsedBursarConfigDict(
      loadConfigFromDict(config, this.providerEnvironment),
    );
    return this.catalogRepo.publishCatalogDraft(canonical, label ?? null);
  }

  async getCatalogHistory(): Promise<CatalogRevisionSummary[]> {
    const rows = await this.catalogRepo.getCatalogHistory();
    return rows.map((r) => ({
      id: r.id,
      version: r.version,
      label: r.label,
      active: r.active,
      createdAt: r.created_at,
    }));
  }

  async getCatalogRevision(version: number): Promise<CatalogRevision | null> {
    const row = await this.catalogRepo.getCatalogRevision(version);
    return row === null ? null : normalizeCatalogRevision(row);
  }

  async activateCatalogRevision(version: number, rollout?: CatalogRollout | null): Promise<string> {
    const target = await this.getCatalogRevision(version);
    const parsedRollout = loadCatalogRollout(rollout ?? {});
    if (target != null) {
      validateCatalogRollout(
        loadConfigFromDict(target.config, this.providerEnvironment),
        parsedRollout,
      );
    }
    const row = await this.catalogRepo.activateCatalogRevision(
      version,
      canonicalCatalogRolloutDict(parsedRollout),
    );
    return row.id;
  }

  async getUserPlan(userId: string): Promise<GetUserPlanResult> {
    const row = await this.planRepo.getUserPlan(userId);
    if (!row) {
      return {
        userId,
        planId: null,
        planKey: null,
        planLabel: null,
        allowance: null,
        entitlements: {},
        rateCard: null,
        creditPolicy: null,
        admission: null,
        allowedOperations: [],
        operationAccess: null,
        planAssignedAt: null,
        planAssignmentEndsAt: null,
        assignmentSourceType: null,
        assignmentSourceId: null,
        catalogRevisionPinned: false,
        catalogVersion: null,
      };
    }
    let allowance: GetUserPlanResult["allowance"] = null;
    if (row.credit_allowance_amount != null) {
      const priority = row.credit_allowance_priority;
      const resetUnit = row.credit_allowance_reset_unit;
      const resetCount = row.credit_allowance_reset_count;
      const resetAnchor = row.credit_allowance_reset_anchor;
      const resetTimezone = row.credit_allowance_reset_timezone;
      if (
        priority == null ||
        resetUnit == null ||
        resetCount == null ||
        resetAnchor == null ||
        resetTimezone == null
      ) {
        throw new StoreError("get_user_plan returned an incomplete allowance policy");
      }
      allowance = {
        amount: dec(row.credit_allowance_amount),
        priority,
        resetUnit,
        resetCount,
        resetAnchor,
        resetTimezone,
      };
    }
    const admissionOperations = Object.fromEntries(
      Object.entries(row.operation_admission).map(([operation, policy]) => [
        operation,
        { maxInFlight: policy.max_in_flight },
      ]),
    );
    return {
      userId: row.user_id,
      planId: row.plan_id,
      planKey: row.plan_key,
      planLabel: row.plan_label,
      allowance,
      entitlements: row.entitlements,
      rateCard: row.rate_card,
      creditPolicy:
        row.credit_policy_type == null
          ? null
          : {
              type: row.credit_policy_type,
              creditLimit: row.credit_limit == null ? null : dec(row.credit_limit),
            },
      admission:
        row.admission_max_in_flight == null &&
        Object.keys(admissionOperations).length === 0 &&
        Object.keys(row.deferred_settlement).length === 0
          ? null
          : {
              maxInFlight: row.admission_max_in_flight,
              operations: admissionOperations,
              deferredSettlement: row.deferred_settlement,
            },
      allowedOperations: row.allowed_operations,
      operationAccess: row.operation_access,
      planAssignedAt: row.plan_assigned_at,
      planAssignmentEndsAt: row.plan_assignment_ends_at,
      assignmentSourceType: row.assignment_source_type,
      assignmentSourceId: row.assignment_source_id,
      catalogRevisionPinned: row.catalog_revision_pinned,
      catalogVersion: row.catalog_revision_no,
    };
  }

  async checkFeature(userId: string, feature: string): Promise<CheckFeatureResult> {
    const entitlement = await this.planRepo.getEntitlement(userId, feature);
    const value = entitlement?.feature_value ?? null;
    return {
      userId,
      feature,
      value,
      hasFeature: entitlement != null && value !== null && value !== undefined && value !== false,
    };
  }

  async setUserPlan(
    userId: string,
    planKey: string,
    planAssignedAt?: Date | null,
  ): Promise<SetUserPlanResult> {
    const row = await this.planRepo.setUserPlan(
      userId,
      planKey,
      planAssignedAt?.toISOString() ?? null,
    );
    return {
      userId: row.user_id,
      planId: requireText(row.plan_id, "set_subject_plan"),
      planKey: row.plan_key,
      planAssignedAt: row.plan_assigned_at,
      assignmentState: row.assignment_state,
    };
  }

  async unsetUserPlan(userId: string): Promise<UnsetUserPlanResult> {
    const row = await this.planRepo.unsetUserPlan(userId);
    return { userId: row.user_id };
  }

  async setPlanRevisionPin(userId: string, pinned: boolean): Promise<boolean> {
    return this.planRepo.setPlanRevisionPin(userId, pinned);
  }

  async applyDuePlanChanges(limit = 100): Promise<number> {
    if (!Number.isInteger(limit) || limit < 1 || limit > 1000) {
      throw new RangeError("plan change limit must be an integer between 1 and 1000");
    }
    return this.planRepo.applyDuePlanChanges(limit);
  }

  async startPlanMigration(
    fromPlanId: string | null,
    toPlanId: string,
  ): Promise<PlanMigrationStartResult> {
    const migrationId = await this.planRepo.startPlanMigration(fromPlanId, toPlanId);
    return { migrationId };
  }

  async migratePlanBatch(
    migrationId: string,
    batchSize?: number,
  ): Promise<PlanMigrationBatchResult> {
    const row = await this.planRepo.migratePlanBatch(migrationId, batchSize);
    return {
      migrated: row.migrated,
      done: row.done,
      nextCursor: row.next_cursor,
    };
  }

  async getQuotaState(userId: string, quotaKey?: string | null): Promise<QuotaState[]> {
    const rows = await this.planRepo.getQuotaState(userId, quotaKey);
    return rows.map((row) => ({
      userId: row.user_id,
      quotaKey: row.quota_key,
      operation: row.operation_key,
      measure: row.measure_key,
      limit: dec(row.quota_limit),
      consumed: dec(row.consumed),
      reserved: dec(row.reserved),
      remaining: dec(row.remaining),
      overage: dec(row.overage),
      enforcement: row.enforcement,
      windowStart: row.window_start,
      windowEnd: row.window_end,
      emitAtPercent: row.emit_at_percent,
    }));
  }

  async listQuotaEvents(userId: string, options?: ListQuotaEventsOptions): Promise<QuotaEvent[]> {
    const limit = options?.limit ?? 100;
    if (!Number.isInteger(limit) || limit < 1 || limit > 500) {
      throw new RangeError("quota event limit must be an integer between 1 and 500");
    }
    if (options?.afterId != null && options.after == null) {
      throw new TypeError("afterId requires after");
    }
    const rows = await this.planRepo.listQuotaEvents(
      userId,
      options?.after instanceof Date ? options.after.toISOString() : (options?.after ?? null),
      limit,
      options?.idempotencyKey ?? null,
      options?.afterId ?? null,
    );
    return rows.map((row) => ({
      eventId: row.event_id,
      quotaKey: row.quota_key,
      operation: row.operation_key,
      measure: row.measure_key,
      eventType: row.event_type,
      thresholdPercent: row.threshold_percent,
      idempotencyKey: row.idempotency_key,
      usageChargeId: row.usage_charge_id,
      createdAt: row.created_at,
    }));
  }

  async checkAllowance(userId: string): Promise<AllowanceResult | null> {
    const row = await this.planRepo.checkAllowance(userId);
    if (!row) return null;
    return {
      planId: row.plan_id,
      allowanceRemaining: dec(row.allowance_remaining),
      periodStart: row.period_start,
      periodEnd: row.period_end,
    };
  }

  async revokeCreditsByEntryType(userId: string, entryType: string): Promise<RevokeCreditsResult> {
    const row = await this.deductionRepo.revokeCreditsByEntryType(userId, entryType);
    if (row.error_code !== null) {
      throw new StoreError(`revoke_subject_credits_by_operation failed: ${row.error_code}`);
    }
    return {
      userId: row.user_id,
      entryType: row.entry_type,
      revoked: dec(row.revoked),
      balanceAfter: dec(row.balance_after),
    };
  }

  async refundCredits(entryId: string, options: RefundCreditsOptions): Promise<RefundResult> {
    const stableKey = requireStableKey(options?.idempotencyKey);
    const row = await this.deductionRepo.refundCredits(
      entryId,
      options?.amount != null ? decParam(new PricingDecimal(options.amount)) : null,
      stableKey,
      options?.reason ?? null,
      JSON.stringify(callerMetadata(options?.metadata)),
    );
    if (row.error !== null) {
      return {
        refundEntryId: null,
        originalEntryId: entryId,
        userId: row.user_id ?? null,
        amount: row.amount == null ? null : dec(row.amount),
        newBalance: row.new_balance == null ? null : dec(row.new_balance),
        error: row.error,
        bucketBreakdown: null,
      };
    }
    return {
      refundEntryId: requireText(row.refund_entry_id, "refund_credit_by_entry"),
      originalEntryId: entryId,
      userId: requireText(row.user_id, "refund_credit_by_entry"),
      amount: dec(row.amount),
      newBalance: dec(row.new_balance),
      error: null,
      bucketBreakdown: decRecord(row.bucket_breakdown),
    };
  }

  async aggregateStats(start: Date, end: Date): Promise<AggregateStats> {
    validateAnalyticsRange(start, end);
    const row = await this.analyticsRepo.aggregateStats(start.toISOString(), end.toISOString());
    return {
      totalCreditsConsumed: dec(row.total_credits_consumed),
      activeUsers: row.active_users,
      avgDailySpend: dec(row.avg_daily_spend),
      topModel: row.top_model,
      topUser: row.top_user,
    };
  }

  async spendByUser(start: Date, end: Date): Promise<SpendByUserRow[]> {
    validateAnalyticsRange(start, end);
    const rows = await this.analyticsRepo.spendByUser(start.toISOString(), end.toISOString());
    return rows.map((r) => ({
      userId: r.subject_id,
      totalSpend: dec(r.total_spend),
      entryCount: r.charge_count,
    }));
  }

  async spendByModel(start: Date, end: Date): Promise<SpendByModelRow[]> {
    validateAnalyticsRange(start, end);
    const rows = await this.analyticsRepo.spendByModel(start.toISOString(), end.toISOString());
    return rows.map((r) => ({
      model: r.model,
      totalSpend: dec(r.total_spend),
      entryCount: r.charge_count,
    }));
  }

  async topUsers(limit: number, start: Date, end: Date): Promise<TopUserRow[]> {
    if (!Number.isInteger(limit) || limit < 1 || limit > 10_000) {
      throw new RangeError("topUsers limit must be between 1 and 10000");
    }
    validateAnalyticsRange(start, end);
    const rows = await this.analyticsRepo.spendByUser(
      start.toISOString(),
      end.toISOString(),
      limit,
    );
    return rows.map((r) => ({
      userId: r.subject_id,
      totalSpend: dec(r.total_spend),
    }));
  }

  async dailySpend(start: Date, end: Date): Promise<DailySpendRow[]> {
    validateAnalyticsRange(start, end);
    const rows = await this.analyticsRepo.dailySpend(start.toISOString(), end.toISOString());
    return rows.map((r) => ({
      date: r.day,
      totalSpend: dec(r.total_spend),
      entryCount: r.charge_count,
    }));
  }

  async getLedgerEntry(userId: string, entryId: string): Promise<LedgerEntry | null> {
    const row = await this.analyticsRepo.getLedgerEntry(userId, entryId);
    if (!row) return null;
    return mapLedgerEntry(row);
  }

  private async listLedgerPage(
    userId: string,
    options: ListLedgerEntriesOptions | ListUsageEntriesOptions | undefined,
    usageOnly: boolean,
  ): Promise<LedgerPage> {
    const limit = options?.limit ?? DEFAULT_PAGE_SIZE;
    if (!Number.isInteger(limit) || limit < 1 || limit > MAX_PAGE_SIZE) {
      throw new RangeError(`limit must be an integer between 1 and ${MAX_PAGE_SIZE}`);
    }
    const cursor = options?.cursor ?? null;
    const entryTypes = usageOnly
      ? ["usage"]
      : options && "entryTypes" in options
        ? (options.entryTypes ?? null)
        : null;
    const rows = await this.analyticsRepo.listLedgerEntries(
      userId,
      entryTypes,
      options?.fromDate?.toISOString() ?? null,
      options?.toDate?.toISOString() ?? null,
      limit + 1,
      cursor?.createdAt ?? null,
      cursor?.entryId ?? null,
      usageOnly,
    );
    const hasMore = rows.length > limit;
    const items = rows.slice(0, limit).map(mapLedgerEntry);
    const last = items.at(-1);
    return {
      items,
      nextCursor: hasMore && last ? { createdAt: last.createdAt, entryId: last.entryId } : null,
    };
  }

  async listLedgerEntries(userId: string, options?: ListLedgerEntriesOptions): Promise<LedgerPage> {
    return this.listLedgerPage(userId, options, false);
  }

  async listUsageEntries(userId: string, options?: ListUsageEntriesOptions): Promise<LedgerPage> {
    return this.listLedgerPage(userId, options, true);
  }

  async listUsageCharges(
    userId: string,
    options?: ListUsageChargesOptions,
  ): Promise<UsageChargePage> {
    const limit = options?.limit ?? DEFAULT_PAGE_SIZE;
    if (!Number.isInteger(limit) || limit < 1 || limit > MAX_PAGE_SIZE) {
      throw new RangeError(`limit must be an integer between 1 and ${MAX_PAGE_SIZE}`);
    }
    const cursor = options?.cursor ?? null;
    const rows = await this.analyticsRepo.listUsageCharges(
      userId,
      options?.fromDate?.toISOString() ?? null,
      options?.toDate?.toISOString() ?? null,
      limit + 1,
      cursor?.eventAt ?? null,
      cursor?.usageId ?? null,
      options?.includeRecordOnly ?? true,
    );
    const hasMore = rows.length > limit;
    const items = rows.slice(0, limit).map(mapUsageCharge);
    const last = items.at(-1);
    return {
      items,
      nextCursor: hasMore && last ? { eventAt: last.eventAt, usageId: last.usageId } : null,
    };
  }

  async createTeam(
    ownerSubjectId: string,
    name: string,
    options: CreateTeamOptions,
  ): Promise<CreateTeamResult> {
    const idempotencyKey = requireStableKey(options?.idempotencyKey);
    const initialBalance = options?.initialBalance ?? ZERO;
    const row = await this.teamRepo.createTeam(
      ownerSubjectId,
      name,
      idempotencyKey,
      decParam(initialBalance),
    );
    if (row.error_code !== null) throw new StoreError(row.error_code);
    return {
      teamId: requireText(row.team_id, "create_team"),
      name: requireText(row.name, "create_team"),
      idempotent: row.idempotent,
    };
  }

  async getTeamBalance(teamId: string): Promise<TeamBalanceResult | null> {
    const row = await this.teamRepo.getTeamBalance(teamId);
    if (!row) return null;
    return {
      teamId: row.team_id,
      name: row.name,
      balance: dec(row.balance),
      memberCount: row.member_count,
    };
  }

  async addTeamMember(
    teamId: string,
    userId: string,
    role: TeamRole = "member",
    spendCap?: Decimal | null,
  ): Promise<AddTeamMemberResult> {
    const row = await this.teamRepo.addTeamMember(
      teamId,
      userId,
      role,
      spendCap != null ? decParam(spendCap) : null,
    );
    return {
      teamId: row.team_id,
      userId: row.user_id,
      role: row.role,
    };
  }

  async getTeamMembers(teamId: string): Promise<TeamMember[]> {
    const rows = await this.teamRepo.getTeamMembers(teamId);
    return rows.map((r) => ({
      userId: r.user_id,
      role: r.role,
      spendCap: r.spend_cap != null ? dec(r.spend_cap) : null,
      totalSpent: dec(r.total_spent),
    }));
  }

  async removeTeamMember(teamId: string, userId: string): Promise<boolean> {
    return this.teamRepo.removeTeamMember(teamId, userId);
  }

  async deductTeam(
    teamId: string,
    userId: string,
    amount: Decimal,
    options: DeductTeamStoreOptions,
  ): Promise<TeamDeductionResult> {
    if (amount.isNegative() && !amount.isZero())
      throw new RangeError("team deduction amount must be non-negative");
    const meta: CreditMetadata = { ...(options?.metadata ?? {}) };
    const effectiveIdempotencyKey = requireStableKey(options?.idempotencyKey);
    meta.idempotency_key = effectiveIdempotencyKey;
    const operation = z.string().min(1).safeParse(meta.operation).data ?? "team_usage";
    const row = await this.teamRepo
      .deductTeam(
        teamId,
        userId,
        decParam(amount),
        effectiveIdempotencyKey,
        operation,
        JSON.stringify(meta),
        options.expectedPricing?.planId ?? null,
        options.expectedPricing?.catalogVersion ?? null,
      )
      .catch(mapStaleQuote);
    if (row.error !== null) {
      return {
        entryId: null,
        teamId,
        userId,
        amount: dec(row.amount),
        teamBalanceAfter: row.team_balance_after == null ? null : dec(row.team_balance_after),
        idempotent: false,
        error: row.error,
      };
    }
    return {
      entryId: row.entry_id,
      teamId: row.team_id,
      userId: row.user_id,
      amount: dec(row.amount),
      teamBalanceAfter: dec(row.team_balance_after),
      idempotent: row.replayed,
      error: null,
    };
  }

  async sweepExpiredCredits(dryRun = false, userId?: string, limit = 100): Promise<SweepResult> {
    const row = await this.bucketRepo.sweepExpiredCredits(dryRun, userId, limit);
    return {
      expiredCount: row.expired_count,
      expiredAmount: dec(row.expired_amount),
      dryRun,
      expiredByBucket: Object.fromEntries(
        Object.entries(row.expired_by_bucket).map(([key, value]) => [key, dec(value)]),
      ),
    };
  }

  async getBucketBalances(userId: string): Promise<BucketBalancesResult> {
    const envelope = await this.bucketRepo.getBucketBalances(userId);
    const buckets: BucketBalance[] = envelope.buckets.map((row) => ({
      bucketKey: row.bucket_key,
      label: row.label,
      priority: row.priority,
      expires: row.expires,
      balance: dec(row.balance),
    }));
    return { userId, buckets, totalBalance: dec(envelope.total_balance) };
  }

  async executeGrantProgram(
    request: ExecuteGrantProgramRequest,
  ): Promise<GrantProgramAwardResult[]> {
    const rows = await this.balanceRepo.executeGrantProgram({
      trigger: request.trigger,
      programKey: request.programKey,
      subjectId: request.subjectId,
      eventKey: request.eventKey,
      referrerSubjectId: request.referrerSubjectId ?? null,
      region: request.region ?? null,
      metadata: JSON.stringify(callerMetadata(request.metadata)),
    });
    return rows.map(grantProgramAward);
  }

  async provisionAccount(input: AccountCreatedInput): Promise<AccountCreatedResult> {
    const row = await this.balanceRepo.provisionAccount(input);
    if (row.error_code !== null) {
      if (row.error_code === "missing_active_catalog") {
        throw new CatalogNotLoadedError("No active Bursar catalog is available");
      }
      throw new ConfigError("The active catalog has no default account plan");
    }
    return {
      accountId: input.accountId,
      planKey: row.plan_key,
      planAssigned: row.plan_assigned,
      grants: row.grants.map(grantProgramAward),
    };
  }
}

function grantProgramAward(row: GrantProgramAwardRow): GrantProgramAwardResult {
  if (row.error_code !== null) {
    return {
      grantEventId: null,
      grantAwardId: null,
      recipientSubjectId: null,
      ledgerEntryId: null,
      amount: null,
      replayed: false,
      error: row.error_code,
    };
  }
  return {
    grantEventId: requireText(row.grant_event_id, "execute_grant_program"),
    grantAwardId: requireText(row.grant_award_id, "execute_grant_program"),
    recipientSubjectId: requireText(row.recipient_subject_id, "execute_grant_program"),
    ledgerEntryId: requireText(row.ledger_entry_id, "execute_grant_program"),
    amount: dec(row.amount),
    replayed: row.replayed,
    error: null,
  };
}

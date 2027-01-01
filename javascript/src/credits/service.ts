import { Decimal } from "decimal.js";
import { type NormalizedLogger, normalizeLogger } from "../shared/logger.js";
import {
  ConfigError,
  IdempotencyConflictError,
  LeaseNotFoundError,
  RefundError,
  StoreError,
} from "../errors.js";
import type { PricingEngine } from "../engine.js";
import type { PublicCatalogScope } from "../catalog.js";
import { CatalogService } from "../catalog-service.js";
import type {
  AddCreditsResult,
  AggregateStats,
  AllowanceResult,
  AvailableResult,
  BalanceResult,
  BucketBalancesResult,
  CanAffordResult,
  CheckFeatureResult,
  CreditMetadata,
  DailySpendRow,
  DeductionSuccess,
  ExecuteGrantProgramRequest,
  GetUserPlanResult,
  GrantProgramAwardResult,
  LedgerEntry,
  LedgerPage,
  LeaseSuccess,
  ListLedgerEntriesOptions,
  ListQuotaEventsOptions,
  ListUsageChargesOptions,
  ListUsageEntriesOptions,
  QuotaEvent,
  QuotaState,
  RefundSuccess,
  RevokeCreditsResult,
  ReleaseResult,
  SetUserPlanResult,
  UnsetUserPlanResult,
  SpendByModelRow,
  SpendByUserRow,
  SweepResult,
  TopUserRow,
  UsageChargePage,
  UsageAnalyticsStore,
  UsageChargeStore,
  UsageRecordSuccess,
  OperationReceipt,
  UsageChargeReversal,
} from "./types/index.js";
import type { CreditStore } from "./store.js";
import type { CreditEventEmitter, CreditEventType } from "./events.js";
import type { UsageMetrics } from "../metrics.js";
import { raiseOperationError } from "./service-errors.js";
import { LowBalanceMonitor } from "./low-balance-monitor.js";
import { EntitlementService } from "./entitlement-service.js";
import { CatalogRuntime } from "./catalog-runtime.js";
import { toDecimal } from "./amount.js";
import { ratedMeasures, ratedDimensions, callerMetadata } from "./rated-wire.js";
import { CreditLeaseWorkflow } from "./lease-workflow.js";
import { requireStableKey } from "../shared/idempotency.js";
import { getDefaultInstrumentation, type Instrumentation } from "../telemetry/index.js";
import type { StructuredObject } from "../shared/json.js";
import type {
  AddCreditsOptions,
  BeginBilledOperationOptions,
  BilledOperation,
  CanAffordOptions,
  CanAffordRequest,
  HoldJobOptions,
  CreditsServiceOptions,
  DeductCreditsOptions,
  DeductFlatJobOptions,
  DeductOptions,
  ExactAmount,
  GrantSubscriptionCycleOptions,
  MetricsOrAmount,
  PostDeductionContext,
  RecordUsageOptions,
  RefundCreditsOptions,
  ReverseUsageChargeOptions,
  ReserveOptions,
  ResumeBilledOperationOptions,
  RunBilledOptions,
  SettleOptions,
} from "./service-types.js";

export type * from "./service-types.js";

interface CreditsServiceSettings {
  options?: CreditsServiceOptions;
  emitter?: CreditEventEmitter;
  engine?: PricingEngine;
  storefrontScope?: PublicCatalogScope;
}

const DEFAULT_LEASE_TTL_SECONDS = 600;

function positiveAmount(value: ExactAmount, operation: string): Decimal {
  const amount = toDecimal(value);
  if (!amount.isFinite() || !amount.gt(0)) {
    throw new RangeError(`${operation} amount must be finite and greater than zero`);
  }
  return amount;
}

/** Prices credit operations and emits lifecycle events after each store call. */
export class CreditsService {
  readonly entitlements: EntitlementService;
  readonly catalog: CatalogService;
  private readonly analytics: UsageAnalyticsStore;
  private readonly usageStore: UsageChargeStore;
  private readonly catalogRuntime: CatalogRuntime;
  private readonly leases: CreditLeaseWorkflow;
  private readonly emitter?: CreditEventEmitter;
  private readonly balanceMonitor: LowBalanceMonitor;
  private readonly logger: NormalizedLogger;
  private readonly instrumentation: Instrumentation;
  private readonly postDeductionHooks = new Set<
    (context: PostDeductionContext) => void | Promise<void>
  >();

  constructor(
    private readonly store: CreditStore,
    { options, engine, emitter, storefrontScope }: CreditsServiceSettings = {},
  ) {
    this.instrumentation = options?.instrumentation ?? getDefaultInstrumentation();
    this.analytics = options?.analytics ?? store;
    this.usageStore = options?.usageStore ?? store;
    this.emitter = emitter;
    this.logger = normalizeLogger(options?.logger);
    if (options?.postDeduction) this.postDeductionHooks.add(options.postDeduction);
    this.catalogRuntime = new CatalogRuntime(
      store,
      engine ?? null,
      this.logger,
      options?.catalogCacheTtlMs ?? 300_000,
    );
    this.catalog = new CatalogService(this.catalogRuntime, storefrontScope);
    this.balanceMonitor = new LowBalanceMonitor(
      options?.lowBalance,
      (type, userId, data) => this.emit(type, userId, data),
      this.logger,
    );
    this.leases = new CreditLeaseWorkflow(
      store,
      this.catalogRuntime,
      this.logger,
      {
        ttlSeconds: options?.defaultTtlSeconds ?? DEFAULT_LEASE_TTL_SECONDS,
      },
      {
        emit: (type, userId, data) => this.emit(type, userId, data),
        emitQuotaEvents: (userId, idempotencyKey) => this.emitQuotaEvents(userId, idempotencyKey),
        afterSettlement: (userId, key, result) => this.afterCharge(userId, key, "settle", result),
      },
    );
    this.entitlements = new EntitlementService(store, this.catalogRuntime, this.leases);
  }

  private async afterCharge(
    userId: string,
    key: string,
    source: "deduct" | "settle",
    result: DeductionSuccess,
  ): Promise<void> {
    if (result.idempotent) return;
    await this.balanceMonitor.afterCharge(userId, result);
    await this.emitQuotaEvents(userId, key);
    await this.afterDeduction(userId, source, result);
  }

  /**
   * Register an awaited post-commit deduction hook. A failing hook is logged
   * and isolated so it can never roll back an already committed charge.
   */
  addPostDeductionHook(hook: (context: PostDeductionContext) => void | Promise<void>): () => void {
    this.postDeductionHooks.add(hook);
    return () => this.postDeductionHooks.delete(hook);
  }

  private async afterDeduction(
    userId: string,
    source: PostDeductionContext["source"],
    deduction: PostDeductionContext["deduction"],
  ): Promise<void> {
    for (const hook of this.postDeductionHooks) {
      try {
        await hook({ userId, source, deduction });
      } catch (error) {
        this.logger.warn("[CreditsService] post-deduction hook failed", {
          userId,
          source,
          error: error instanceof Error ? error.message : String(error),
        });
      }
    }
  }

  /** Reverse a failed operation's charge, allowance and quota usage. */
  async reverseUsageCharge(
    userId: string,
    chargeId: string,
    options: ReverseUsageChargeOptions,
  ): Promise<UsageChargeReversal> {
    const result = await this.store.reverseUsageCharge(userId, chargeId, {
      ...options,
      idempotencyKey: requireStableKey(options.idempotencyKey),
    });
    if (result.errorCode === "idempotency_conflict")
      throw new IdempotencyConflictError("Usage charge reversal idempotency_conflict");
    if (result.errorCode)
      throw new RefundError(`Usage charge reversal rejected: ${result.errorCode}`);
    if (!result.reversalId || result.refundedAmount == null || result.allowanceRestored == null) {
      throw new StoreError("successful usage reversal is missing committed fields");
    }
    return result;
  }

  /** Look up a durable charge or lease after an ambiguous outcome. */
  async getOperationReceipt(
    userId: string,
    key: string,
    kind: "charge" | "lease",
  ): Promise<OperationReceipt | null> {
    return this.store.getOperationReceipt(userId, requireStableKey(key), kind);
  }

  getUserPlan(userId: string): Promise<GetUserPlanResult> {
    return this.store.getUserPlan(userId);
  }

  checkFeature(userId: string, feature: string): Promise<CheckFeatureResult> {
    return this.store.checkFeature(userId, feature);
  }

  getQuotaState(userId: string, quotaKey?: string | null): Promise<QuotaState[]> {
    return this.store.getQuotaState(userId, quotaKey);
  }

  listQuotaEvents(userId: string, options?: ListQuotaEventsOptions): Promise<QuotaEvent[]> {
    return this.store.listQuotaEvents(userId, options);
  }

  movePlanAccounts(
    fromPlan: string,
    toPlan: string,
    options?: { limit?: number },
  ): Promise<number> {
    return this.store.movePlanAccounts(fromPlan, toPlan, options);
  }

  async revokeCreditsByEntryType(userId: string, entryType: string): Promise<RevokeCreditsResult> {
    const result = await this.store.revokeCreditsByEntryType(userId, entryType);
    if (result.revoked.gt(0)) {
      this.emit("credits.revoked", userId, {
        userId,
        entryType,
        amount: result.revoked,
        balanceAfter: result.balanceAfter,
      });
      await this.balanceMonitor.signalCrossing(
        userId,
        result.balanceAfter.plus(result.revoked),
        result.balanceAfter,
      );
    }
    return result;
  }

  /** Execute an application-driven catalog grant program. */
  async executeGrantProgram(
    request: ExecuteGrantProgramRequest,
  ): Promise<GrantProgramAwardResult[]> {
    return this.instrumentation.run("credits.grant_program", undefined, () =>
      this.store.executeGrantProgram(request),
    );
  }

  getLedgerEntry(userId: string, entryId: string): Promise<LedgerEntry | null> {
    return this.store.getLedgerEntry(userId, entryId);
  }

  getAvailable(userId: string): Promise<AvailableResult> {
    return this.store.getAvailable(userId);
  }

  aggregateStats(start: Date, end: Date): Promise<AggregateStats> {
    return this.analytics.aggregateStats(start, end);
  }

  spendByUser(start: Date, end: Date): Promise<SpendByUserRow[]> {
    return this.analytics.spendByUser(start, end);
  }

  spendByModel(start: Date, end: Date): Promise<SpendByModelRow[]> {
    return this.analytics.spendByModel(start, end);
  }

  listLedgerEntries(userId: string, options?: ListLedgerEntriesOptions): Promise<LedgerPage> {
    return this.store.listLedgerEntries(userId, options);
  }

  listUsageEntries(userId: string, options?: ListUsageEntriesOptions): Promise<LedgerPage> {
    return this.store.listUsageEntries(userId, options);
  }

  listUsageCharges(userId: string, options?: ListUsageChargesOptions): Promise<UsageChargePage> {
    return this.usageStore.listUsageCharges(userId, options);
  }

  topUsers(limit: number, start: Date, end: Date): Promise<TopUserRow[]> {
    return this.analytics.topUsers(limit, start, end);
  }

  dailySpend(start: Date, end: Date): Promise<DailySpendRow[]> {
    return this.analytics.dailySpend(start, end);
  }

  /** Emit a credit lifecycle event. No-op if no emitter is configured. */
  private emit(type: CreditEventType, userId: string, data?: StructuredObject): void {
    this.emitter?.emit({ type, timestamp: new Date(), userId, data });
  }

  private async emitQuotaEvents(userId: string, idempotencyKey: string): Promise<void> {
    if (
      !this.emitter?.hasListeners("credits.quota_blocked") &&
      !this.emitter?.hasListeners("credits.quota_threshold")
    )
      return;
    let events: QuotaEvent[];
    try {
      events = await this.store.listQuotaEvents(userId, {
        idempotencyKey,
        limit: 100,
      });
    } catch (error) {
      this.logger.warn("[CreditsService] failed to fetch quota events", {
        userId,
        idempotencyKey,
        error: error instanceof Error ? error.message : String(error),
      });
      return;
    }
    for (const event of events) {
      const data = {
        quotaKey: event.quotaKey,
        operation: event.operation,
        measure: event.measure,
        thresholdPercent: event.thresholdPercent,
        usageChargeId: event.usageChargeId,
        idempotencyKey: event.idempotencyKey,
      };
      if (event.eventType === "blocked") {
        this.emit("credits.quota_blocked", userId, data);
      } else {
        this.emit("credits.quota_threshold", userId, data);
      }
    }
  }

  /**
   * Set a user's subscription plan and emit ``credits.plan_changed``.
   *
   * The store call is awaited so a persistence failure surfaces to the caller.
   * The event is emitted only after the store write succeeds.
   */
  async setUserPlan(
    userId: string,
    planKey: string,
    planAssignedAt?: Date | null,
  ): Promise<SetUserPlanResult> {
    this.logger.info("[CreditsService] setUserPlan", {
      planKey,
      planAssignedAt,
    });
    const result = await this.store.setUserPlan(userId, planKey, planAssignedAt);
    this.emit("credits.plan_changed", userId, {
      userId,
      planKey,
      planAssignedAt: result.planAssignedAt?.toISOString() ?? null,
      assignmentState: result.assignmentState,
      timestamp: new Date().toISOString(),
    });
    return result;
  }

  /** Unset a user's subscription plan and emit the plan-change event. */
  async unsetUserPlan(userId: string): Promise<UnsetUserPlanResult> {
    const result = await this.store.unsetUserPlan(userId);
    this.emit("credits.plan_changed", userId, {
      userId,
      planKey: null,
      timestamp: new Date().toISOString(),
    });
    return result;
  }

  async getBalance(userId: string): Promise<BalanceResult> {
    return await this.store.getBalance(userId);
  }

  /** Add credits to a user's account. */
  async addCredits(
    userId: string,
    amount: ExactAmount,
    options: AddCreditsOptions,
  ): Promise<AddCreditsResult> {
    return this.instrumentation.run("credits.grant", undefined, () =>
      this.addCreditsUninstrumented(userId, amount, options),
    );
  }

  private async addCreditsUninstrumented(
    userId: string,
    amount: ExactAmount,
    options: AddCreditsOptions,
  ): Promise<AddCreditsResult> {
    const idempotencyKey = requireStableKey(options?.idempotencyKey);
    const type = options.type ?? "adjustment";
    this.logger.info("[CreditsService] addCredits", {
      amount,
      type,
      bucket: options.bucket,
    });
    const result = await this.store.addCredits(userId, positiveAmount(amount, "addCredits"), {
      ...options,
      type,
      idempotencyKey,
    });
    this.emit("credits.added", userId, {
      entryId: result.entryId,
      amount: result.amount,
      newBalance: result.newBalance,
      type,
      idempotent: result.idempotent ?? false,
    });
    return result;
  }

  /**
   * Deduct a raw credit amount from a user's account.
   *
   * Uses the store's `addCredits` with `type='adjustment'` and a negated
   * amount — the existing validation path for negative/zero adjustments.
   * Use this for refund clawbacks and other administrative deductions that
   * bypass the usage-based `deduct()` flow.
   */
  async deductCredits(
    userId: string,
    amount: ExactAmount,
    options: DeductCreditsOptions,
  ): Promise<AddCreditsResult> {
    const idempotencyKey = requireStableKey(options?.idempotencyKey);
    const entryType = options.entryType ?? "adjustment";
    this.logger.info("[CreditsService] deductCredits", {
      amount,
      entryType,
      bucket: options.bucket,
    });
    const result = await this.store.addCredits(
      userId,
      positiveAmount(amount, "deductCredits").neg(),
      {
        type: entryType,
        metadata: options.metadata,
        bucket: options.bucket,
        idempotencyKey,
      },
    );
    this.emit("credits.deducted", userId, {
      entryId: result.entryId,
      amount: result.amount,
      newBalance: result.newBalance,
      entryType,
      idempotent: result.idempotent ?? false,
    });
    if (!result.idempotent) {
      await this.balanceMonitor.signalCrossing(
        userId,
        result.newBalance.plus(result.amount.abs()),
        result.newBalance,
      );
      await this.afterDeduction(userId, "raw", {
        entryId: result.entryId,
        userId,
        amount: result.amount.abs(),
        allowanceConsumed: new Decimal(0),
        balanceAfter: result.newBalance,
        idempotent: false,
        usageChargeId: null,
        error: null,
        bucketBreakdown: null,
      });
    }
    return result;
  }

  /**
   * Grant one billing-cycle's worth of credits — idempotent-safe for a
   * payment-provider webhook handler (Stripe, etc. — bursar stays
   * provider-agnostic) to call even on webhook redelivery.
   *
   * 1. Supply a stable absolute ``expiresAt`` across retries, if the grant expires.
   * 2. The new cycle is granted via a direct ``store.addCredits`` call
   *    (bypassing {@link addCredits} so only ``credits.cycle_renewed`` fires,
   *    not a duplicate ``credits.added``), threading ``idempotencyKey`` so a
   *    redelivered webhook replays the prior grant instead of double-crediting.
   * 3. Existing bucket credits are never removed here. Subscription renewal
   *    policies that replace prior lots run atomically through BillingService.
   * 4. Emits ``credits.cycle_renewed`` and returns the grant result. Plan
   *    assignment is a separate operation managed by the caller.
   */
  async grantSubscriptionCycle(
    userId: string,
    amount: ExactAmount,
    options: GrantSubscriptionCycleOptions,
  ): Promise<AddCreditsResult> {
    return this.instrumentation.run("credits.grant_subscription_cycle", undefined, () =>
      this.grantSubscriptionCycleUninstrumented(userId, amount, options),
    );
  }

  private async grantSubscriptionCycleUninstrumented(
    userId: string,
    amount: ExactAmount,
    options: GrantSubscriptionCycleOptions,
  ): Promise<AddCreditsResult> {
    const idempotencyKey = requireStableKey(options?.idempotencyKey);
    this.logger.info("[CreditsService] grantSubscriptionCycle", {
      amount,
      bucket: options.bucket,
    });
    if ("ttlDays" in options) {
      throw new ConfigError(
        "grantSubscriptionCycle: use a stable absolute expiresAt instead of ttlDays",
      );
    }
    if ("planKey" in options) {
      throw new ConfigError("grantSubscriptionCycle: assign plans separately with setUserPlan");
    }
    const bucket = options.bucket ?? "subscription";
    const expiresAt = options.expiresAt;
    const amountDec = positiveAmount(amount, "grantSubscriptionCycle");

    const result = await this.store.addCredits(userId, amountDec, {
      type: "purchase",
      metadata: options.metadata,
      expiresAt,
      bucket,
      idempotencyKey,
    });

    this.emit("credits.cycle_renewed", userId, {
      entryId: result.entryId,
      amount: amountDec,
      newBalance: result.newBalance,
      bucket,
      idempotencyKey,
      idempotent: result.idempotent,
    });

    return result;
  }

  // ── Lease lifecycle: atomic admission ───────────────────────────────

  /**
   * Atomically reserve a known estimate or an unknown cost. A null estimate
   * requires `operationType`; a key already settled raises `LeaseSettledError`.
   */
  async reserve(
    userId: string,
    metricsOrAmount: MetricsOrAmount | null,
    options: ReserveOptions,
  ): Promise<LeaseSuccess> {
    return this.instrumentation.run("credits.reserve", undefined, () =>
      this.leases.reserve(userId, metricsOrAmount, options),
    );
  }

  /** Settle even after expiry; omit the actual amount to charge the held amount. */
  async settle(
    userId: string,
    leaseId: string,
    metricsOrAmount: MetricsOrAmount | null = null,
    options?: SettleOptions,
  ): Promise<DeductionSuccess> {
    return this.instrumentation.run("credits.settle", undefined, () =>
      this.leases.settle(userId, leaseId, metricsOrAmount, options),
    );
  }

  async release(userId: string, leaseId: string): Promise<ReleaseResult> {
    return this.instrumentation.run("credits.release", undefined, () =>
      this.leases.release(userId, leaseId),
    );
  }

  renew(userId: string, leaseId: string, ttl?: number | null): Promise<LeaseSuccess> {
    return this.leases.renew(userId, leaseId, ttl);
  }

  /** Preview one admission for display; the result can become stale before reservation. */
  canAfford(
    userId: string,
    metricsOrAmount: MetricsOrAmount | null,
    options?: CanAffordOptions,
  ): Promise<CanAffordResult> {
    return this.leases.canAfford(userId, metricsOrAmount, options);
  }

  /** Preview 1–100 independent admissions for display, not authorization. */
  canAffordMany(userId: string, requests: readonly CanAffordRequest[]): Promise<CanAffordResult[]> {
    return this.leases.canAffordMany(userId, requests);
  }

  getBucketBalances(userId: string): Promise<BucketBalancesResult> {
    return this.leases.getBucketBalances(userId);
  }

  checkAllowance(userId: string): Promise<AllowanceResult | null> {
    return this.leases.checkAllowance(userId);
  }

  async runBilled<T>(
    userId: string,
    options: RunBilledOptions<T>,
  ): Promise<{ result: T; deduction: DeductionSuccess }> {
    return this.leases.runBilled(userId, options);
  }

  beginBilledOperation(
    userId: string,
    options: BeginBilledOperationOptions,
  ): Promise<BilledOperation> {
    return this.leases.beginBilledOperation(userId, options);
  }

  /** Rebuild a lease handle from durable job state without acquiring another hold. */
  resumeBilledOperation(
    userId: string,
    leaseId: string,
    options: ResumeBilledOperationOptions,
  ): BilledOperation {
    return this.leases.resumeBilledOperation(userId, leaseId, options);
  }

  /** Price each charge against one plan snapshot, including record-only usage. */
  private async quoteUsage(
    userId: string,
    metrics: UsageMetrics,
    metadata: CreditMetadata | null | undefined,
  ) {
    const plan = await this.store.getUserPlan(userId);
    const engine = await this.catalogRuntime.engineForPlan(plan);
    const { total, breakdown } = engine.calculate(metrics, {
      rateCard: plan.rateCard ?? undefined,
    });
    // SAFETY: PricingEngine.calculate always emits string-valued completed measures.
    const measures = ratedMeasures(breakdown.measures as Record<string, string>);
    const dimensions = ratedDimensions(metrics.dimensions);
    return {
      amount: total,
      expectedPricing: this.catalogRuntime.expectedPricing(
        plan,
        plan.catalogVersion ?? this.catalogRuntime.pricingVersion(engine),
      ),
      metadata: {
        ...callerMetadata(metadata, true),
        operation: metrics.operation,
        measures,
        dimensions,
        breakdownTotal: total.toFixed(6),
      },
    };
  }

  private async usageRequest(
    userId: string,
    metrics: UsageMetrics,
    idempotencyKey: string,
    caller: CreditMetadata | null | undefined,
  ) {
    const { amount, expectedPricing, metadata } = await this.quoteUsage(userId, metrics, caller);
    const { model, region } = metrics.dimensions ?? {};
    return {
      amount,
      request: {
        idempotencyKey,
        expectedPricing,
        operation: metadata.operation,
        model: typeof model === "string" ? model : null,
        region: typeof region === "string" ? region : null,
        measures: metadata.measures,
        dimensions: metadata.dimensions,
        metadata,
      },
    };
  }

  /** Atomically enforce allowance and quota policy, then debit the net usage charge. */
  async deduct(
    userId: string,
    metrics: UsageMetrics,
    options: DeductOptions,
  ): Promise<DeductionSuccess> {
    return this.instrumentation.run("credits.deduct", undefined, () =>
      this.catalogRuntime.withFreshQuote(() => this.deductUninstrumented(userId, metrics, options)),
    );
  }

  private async deductUninstrumented(
    userId: string,
    metrics: UsageMetrics,
    options: DeductOptions,
  ): Promise<DeductionSuccess> {
    const key = requireStableKey(options?.idempotencyKey);
    const { amount: cost, request } = await this.usageRequest(
      userId,
      metrics,
      key,
      options.metadata,
    );
    // Zero-cost usage must still pass authorization and quota checks.
    const result = await this.store.deductWithAllowance(userId, cost, {
      ...request,
      feature: options.feature ?? null,
    });

    if (result.error !== null) {
      if (result.error === "quota_exceeded") {
        await this.emitQuotaEvents(userId, request.idempotencyKey);
      }
      this.logger.warn("[CreditsService] deduct failed", {
        error: result.error,
        amount: cost,
        model: metrics.dimensions?.model,
        feature: options.feature,
      });
      this.emit("credits.deduct_failed", userId, {
        error: result.error,
        amount: cost,
        model: metrics.dimensions?.model ?? null,
      });
      raiseOperationError(result.error, userId, cost);
    }

    this.emit("credits.deducted", userId, {
      entryId: result.entryId,
      amount: result.amount,
      allowanceConsumed: result.allowanceConsumed,
      balanceAfter: result.balanceAfter,
      model: metrics.dimensions?.model ?? null,
      idempotent: result.idempotent,
    });

    await this.afterCharge(userId, request.idempotencyKey, "deduct", result);
    return result;
  }

  /** Record priced usage without debiting the account. */
  async recordUsage(
    userId: string,
    metrics: UsageMetrics,
    options: RecordUsageOptions,
  ): Promise<UsageRecordSuccess> {
    const key = requireStableKey(options?.idempotencyKey);
    return this.catalogRuntime.withFreshQuote(async () => {
      const { amount, request } = await this.usageRequest(userId, metrics, key, options.metadata);
      const result = await this.store.recordUsage(userId, request.operation, amount, request);
      if (result.error !== null) raiseOperationError(result.error, userId, amount);
      return result;
    });
  }

  /** Deduct the configured fixed cost for one named job. */
  async deductFlatJob(
    userId: string,
    jobName: string,
    options: DeductFlatJobOptions,
  ): Promise<DeductionSuccess> {
    return this.instrumentation.run("credits.deduct", undefined, () =>
      this.catalogRuntime.withFreshQuote(() =>
        this.deductUninstrumented(userId, { operation: jobName }, options),
      ),
    );
  }

  /**
   * Hold the configured price for one job, identified by its stable job key.
   * Repeating an active key returns the same hold; released or expired keys can
   * be held again. A settled key returns `status: "settled"` instead of throwing.
   * Holds last 24 hours by default. The key does not deduplicate the job's work.
   */
  async holdJob(userId: string, jobName: string, options: HoldJobOptions): Promise<LeaseSuccess> {
    return this.instrumentation.run("credits.reserve", undefined, () => {
      const key = requireStableKey(options.jobKey, "jobKey");
      return this.catalogRuntime.withFreshQuote(async () => {
        const plan = await this.store.getUserPlan(userId);
        const metrics = { operation: jobName };
        return this.leases.reserveOnce(
          userId,
          metrics,
          {
            idempotencyKey: key,
            ttl: options.ttl ?? 86_400,
            feature: options.feature,
            metadata: options.metadata,
          },
          true,
          plan,
        );
      });
    });
  }

  /** Settle a job by key, even after expiry; omit actual to charge the hold. */
  async settleJob(
    userId: string,
    jobKey: string,
    actual: MetricsOrAmount | null = null,
    options?: { metadata?: CreditMetadata | null },
  ): Promise<DeductionSuccess> {
    const receipt = await this.getOperationReceipt(
      userId,
      requireStableKey(jobKey, "jobKey"),
      "lease",
    );
    if (!receipt) throw new LeaseNotFoundError(`Job lease not found. user=${userId}`);
    return this.settle(userId, receipt.receiptId, actual, options);
  }

  /** Release a job by key after failed work; returns null if the key is unknown. */
  async releaseJob(userId: string, jobKey: string): Promise<ReleaseResult | null> {
    const receipt = await this.getOperationReceipt(
      userId,
      requireStableKey(jobKey, "jobKey"),
      "lease",
    );
    return receipt ? this.release(userId, receipt.receiptId) : null;
  }

  /** Refund a committed debit, raising a typed error for invalid or duplicate refunds. */
  async refundCredits(entryId: string, options: RefundCreditsOptions): Promise<RefundSuccess> {
    return this.instrumentation.run("credits.refund", undefined, () =>
      this.refundCreditsUninstrumented(entryId, options),
    );
  }

  private async refundCreditsUninstrumented(
    entryId: string,
    options: RefundCreditsOptions,
  ): Promise<RefundSuccess> {
    const idempotencyKey = requireStableKey(options?.idempotencyKey);
    const refundAmount =
      options.amount != null ? positiveAmount(options.amount, "refundCredits") : undefined;
    this.logger.info("[CreditsService] refundCredits", {
      entryId,
      refundAmount,
      reason: options.reason,
    });
    const result = await this.store.refundCredits(entryId, {
      ...options,
      amount: refundAmount,
      idempotencyKey,
    });

    if (result.error !== null) {
      this.logger.warn("[CreditsService] refundCredits failed", {
        entryId,
        error: result.error,
      });
      if (result.userId !== null) {
        this.emit("credits.refund_failed", result.userId, {
          entryId,
          error: result.error,
          reason: options.reason ?? null,
        });
      }
      throw new RefundError(`Refund rejected: ${result.error}`);
    }

    this.emit("credits.refunded", result.userId, {
      entryId,
      refundEntryId: result.refundEntryId,
      amount: result.amount,
      newBalance: result.newBalance,
      reason: options.reason ?? null,
    });
    return result;
  }

  private async runSweep(dryRun: boolean, userId?: string): Promise<SweepResult> {
    const result = await this.store.sweepExpiredCredits(dryRun, userId);
    if (!dryRun && result.expiredCount > 0) {
      this.emit("credits.expired", userId ?? "system", {
        expiredCount: result.expiredCount,
        expiredAmount: result.expiredAmount,
        expiredByBucket: result.expiredByBucket ?? null,
      });
    }
    return result;
  }

  /**
   * Sweep expired credits from all users' balances.
   *
   * When ``dryRun`` is true, reports what would expire without mutating
   * balances. Automatic lazy sweeps remain scoped to one subject.
   */
  async sweepExpiredCredits(dryRun = false): Promise<SweepResult> {
    return await this.runSweep(dryRun);
  }
}

import { ratedMeasures, ratedDimensions, callerMetadata } from "./rated-wire.js";
import { Decimal } from "decimal.js";
import { z } from "zod";
import { retryBursarOperation } from "../retry.js";
import type { NormalizedLogger } from "../shared/logger.js";
import type { CreditEventType } from "./events.js";
import { CatalogRuntime } from "./catalog-runtime.js";
import { isAmount, rejectNativeCreditAmount } from "./amount.js";
import { raiseOperationError } from "./service-errors.js";
import { LeaseSettledError, StoreError } from "../errors.js";
import { requireStableKey, scopedStableKey } from "../shared/idempotency.js";
import type {
  CanAffordOptions,
  CanAffordRequest,
  BeginBilledOperationOptions,
  BilledOperation,
  MetricsOrAmount,
  ReserveOptions,
  ResumeBilledOperationOptions,
  RunBilledOptions,
  SettleOptions,
} from "./service-types.js";
import type { CreditStore } from "./store.js";
import type { StructuredObject } from "../shared/json.js";
import type {
  AllowanceResult,
  BucketBalancesResult,
  CanAffordResult,
  CreditMetadata,
  DeductionSuccess,
  LeaseSuccess,
  ReleaseResult,
  GetUserPlanResult,
} from "./types/index.js";

const identifier = z.string().trim().min(1);

interface LeasePolicy {
  ttlSeconds: number;
}

interface LeaseHooks {
  emit(type: CreditEventType, userId: string, data?: StructuredObject): void;
  emitQuotaEvents(userId: string, idempotencyKey: string): Promise<void>;
  afterSettlement(userId: string, idempotencyKey: string, result: DeductionSuccess): Promise<void>;
}

export class CreditLeaseWorkflow {
  constructor(
    private readonly store: CreditStore,
    private readonly catalogRuntime: CatalogRuntime,
    private readonly logger: NormalizedLogger,
    private readonly policy: LeasePolicy,
    private readonly hooks: LeaseHooks,
  ) {}

  /**
   * Atomically acquire a lease — the only authoritative admission control.
   *
   * Prices known estimates and delegates policy enforcement to the database.
   * An unknown estimate requires an operation type.
   */
  async reserve(
    userId: string,
    metricsOrAmount: MetricsOrAmount | null,
    options: ReserveOptions,
  ): Promise<LeaseSuccess> {
    return this.catalogRuntime.withFreshQuote(() =>
      this.reserveOnce(userId, metricsOrAmount, options, false),
    );
  }

  async reserveOnce(
    userId: string,
    metricsOrAmount: MetricsOrAmount | null,
    options: ReserveOptions,
    allowSettled: boolean,
    planSnapshot?: GetUserPlanResult,
  ): Promise<LeaseSuccess> {
    if (metricsOrAmount !== null) rejectNativeCreditAmount(metricsOrAmount);
    if (metricsOrAmount === null && !options.operationType)
      throw new TypeError("operationType is required for an unknown estimate");
    const leaseIdempotencyKey = requireStableKey(options?.idempotencyKey);
    this.logger.debug("[CreditsService] reserve", {
      feature: options.feature,
      operationType: options.operationType,
    });
    const operationType =
      options.operationType ??
      (metricsOrAmount === null || isAmount(metricsOrAmount) ? "usage" : metricsOrAmount.operation);
    if (
      metricsOrAmount !== null &&
      !isAmount(metricsOrAmount) &&
      operationType !== metricsOrAmount.operation
    ) {
      throw new TypeError("operationType must match the usage metrics operation");
    }
    const plan =
      metricsOrAmount !== null && !isAmount(metricsOrAmount)
        ? (planSnapshot ?? (await this.store.getUserPlan(userId)))
        : null;
    const priced =
      metricsOrAmount === null
        ? null
        : await this.catalogRuntime.costOf(metricsOrAmount, userId, null, plan ?? undefined);
    const amount = priced?.amount ?? null;
    const ttlSeconds = options.ttl != null ? options.ttl : this.policy.ttlSeconds;
    const feature = options.feature ?? null;
    const measures =
      metricsOrAmount === null || isAmount(metricsOrAmount) ? {} : ratedMeasures(priced?.measures);
    const dimensions =
      metricsOrAmount === null || isAmount(metricsOrAmount)
        ? {}
        : ratedDimensions(metricsOrAmount.dimensions);

    const result = await this.store.createLease(userId, amount, operationType, {
      idempotencyKey: leaseIdempotencyKey,
      expectedPricing: plan
        ? this.catalogRuntime.expectedPricing(plan, priced?.catalogVersion ?? null)
        : null,
      ttlSeconds,
      metadata: callerMetadata(
        options.metadata,
        metricsOrAmount !== null && !isAmount(metricsOrAmount),
      ),
      feature,
      measures,
      dimensions,
    });

    if (result.error !== null) {
      if (result.error === "quota_exceeded") {
        await this.hooks.emitQuotaEvents(userId, leaseIdempotencyKey);
      }
      this.hooks.emit("credits.deduct_failed", userId, {
        error: result.error,
        amount,
        stage: "reserve",
        operationType,
      });
      raiseOperationError(result.error, userId, amount);
    }

    if (result.status === "settled" && !allowSettled)
      throw new LeaseSettledError(`Lease already settled. user=${userId}`);

    this.logger.info("[CreditsService] reservation acquired", {
      leaseId: result.leaseId,
      amount: result.amount,
      minimumBalance: result.minimumBalance,
    });
    this.hooks.emit("credits.reserved", userId, {
      leaseId: result.leaseId,
      amount: result.amount,
      available: result.available,
      minimumBalance: result.minimumBalance,
      operationType,
      expiresAt: result.expiresAt,
    });
    await this.hooks.emitQuotaEvents(userId, leaseIdempotencyKey);
    return result;
  }

  /**
   * Charge the actual cost against a lease and finalize it.
   *
   * Bills the full actual cost even if it exceeds the hold. A null or omitted
   * actual charges the held amount, and an expired lease can still be settled.
   */
  async settle(
    userId: string,
    leaseId: string,
    metricsOrAmount: MetricsOrAmount | null = null,
    options?: SettleOptions,
  ): Promise<DeductionSuccess> {
    if (metricsOrAmount !== null) rejectNativeCreditAmount(metricsOrAmount);
    const idempotencyKey =
      options?.idempotencyKey === undefined
        ? `lease:${leaseId}:settle`
        : requireStableKey(options.idempotencyKey);
    this.logger.debug("[CreditsService] settle", { leaseId });
    const priced =
      metricsOrAmount === null
        ? { amount: null, model: null }
        : await this.catalogRuntime.costOf(metricsOrAmount, userId, leaseId);
    const { amount, model } = priced;
    const measures =
      metricsOrAmount === null || isAmount(metricsOrAmount)
        ? {}
        : ratedMeasures("measures" in priced ? priced.measures : undefined);
    const dimensions =
      metricsOrAmount === null || isAmount(metricsOrAmount)
        ? {}
        : ratedDimensions(metricsOrAmount.dimensions);
    const region = typeof dimensions.region === "string" ? dimensions.region : null;

    // Build ledger metadata with caller fields first and protected system fields last.
    const txMeta: CreditMetadata = callerMetadata(
      options?.metadata,
      metricsOrAmount !== null && !isAmount(metricsOrAmount),
    );
    if (metricsOrAmount !== null && !isAmount(metricsOrAmount) && amount !== null) {
      txMeta["operation"] = metricsOrAmount.operation;
      txMeta["measures"] = measures;
      txMeta["dimensions"] = dimensions;
      txMeta["breakdownTotal"] = amount.toFixed(6);
    }

    const result = await this.store.settleLease(userId, leaseId, amount, {
      idempotencyKey,
      model,
      region,
      measures,
      dimensions,
      metadata: txMeta,
    });

    if (result.error !== null) {
      this.hooks.emit("credits.deduct_failed", userId, {
        error: result.error,
        amount,
        stage: "settle",
        leaseId,
      });
      raiseOperationError(result.error, userId, amount);
    }

    this.logger.info("[CreditsService] settled", {
      leaseId,
      amount: result.amount,
      balanceAfter: result.balanceAfter,
      idempotent: result.idempotent,
    });
    this.hooks.emit("credits.deducted", userId, {
      entryId: result.entryId,
      amount: result.amount,
      allowanceConsumed: result.allowanceConsumed,
      balanceAfter: result.balanceAfter,
      model,
      leaseId,
      idempotent: result.idempotent,
    });

    await this.hooks.afterSettlement(userId, idempotencyKey, result);
    return result;
  }

  /** Release a lease without charging; safe to repeat after failed or aborted work. */
  async release(userId: string, leaseId: string): Promise<ReleaseResult> {
    this.logger.debug("[CreditsService] release", { leaseId });
    const result = await this.store.releaseLease(userId, leaseId);
    if (result.released) {
      this.logger.info("[CreditsService] lease released", {
        leaseId,
        reason: result.reason,
      });
      this.hooks.emit("credits.reservation_released", userId, {
        leaseId,
        reason: result.reason,
      });
    }
    return result;
  }

  /** Extend an active lease's expiry without changing its captured policy. */
  async renew(userId: string, leaseId: string, ttl?: number | null): Promise<LeaseSuccess> {
    const ttlSeconds = ttl ?? this.policy.ttlSeconds;
    this.logger.debug("[CreditsService] renew", { leaseId, ttlSeconds });
    const result = await this.store.renewLease(userId, leaseId, ttlSeconds);
    if (result.error !== null) {
      if (result.error === "expired_lease") {
        this.hooks.emit("credits.lease_expired", userId, { leaseId });
      }
      raiseOperationError(result.error, userId, new Decimal(0));
    }
    return result;
  }

  /**
   * Advisory affordability preview for display; results can become stale.
   *
   * Never use this as an admission gate; only ``reserve`` is authoritative.
   */
  async canAfford(
    userId: string,
    metricsOrAmount: MetricsOrAmount | null,
    options?: CanAffordOptions,
  ): Promise<CanAffordResult> {
    return (await this.canAffordMany(userId, [{ estimate: metricsOrAmount, ...options }]))[0]!;
  }

  /** Preview independent admissions with one pricing snapshot. */
  async canAffordMany(
    userId: string,
    requests: readonly CanAffordRequest[],
  ): Promise<CanAffordResult[]> {
    if (requests.length < 1 || requests.length > 100)
      throw new RangeError("requests must contain between 1 and 100 items");
    return this.catalogRuntime.withFreshQuote(async () =>
      this.previewForPlan(userId, requests, await this.store.getUserPlan(userId)),
    );
  }

  async previewForPlan(
    userId: string,
    requests: readonly CanAffordRequest[],
    plan: GetUserPlanResult,
  ): Promise<CanAffordResult[]> {
    const engine = await this.catalogRuntime.engineForPlan(plan);
    const payload = await Promise.all(
      requests.map(async ({ estimate, operationType, feature }) => {
        if (estimate === null && !operationType)
          throw new TypeError("operationType is required for an unknown estimate");
        if (estimate !== null) rejectNativeCreditAmount(estimate);
        const metrics = estimate !== null && !isAmount(estimate) ? estimate : null;
        if (metrics && operationType != null && operationType !== metrics.operation)
          throw new TypeError("operationType must match the usage metrics operation");
        const priced =
          estimate === null ? null : await this.catalogRuntime.costOf(estimate, userId, null, plan);
        return {
          operation: operationType ?? metrics?.operation ?? "usage",
          estimate: priced?.amount ?? null,
          feature: feature ?? null,
          measures: metrics ? ratedMeasures(priced?.measures) : {},
        };
      }),
    );
    const rows = await this.store.previewOperations(
      userId,
      payload,
      plan.planId,
      plan.catalogVersion ?? this.catalogRuntime.pricingVersion(engine),
    );
    if (
      rows.length !== requests.length ||
      new Set(rows.map((row) => row.requestIndex)).size !== requests.length ||
      rows.some((row) => row.requestIndex >= requests.length || row.requestIndex < 0)
    )
      throw new StoreError("preview_operations returned an unexpected set of rows");
    return rows
      .sort((a, b) => a.requestIndex - b.requestIndex)
      .map((row) => ({
        affordable: row.errorCode === null,
        spendable: row.spendable,
        cost: payload[row.requestIndex]!.estimate,
        reason: row.errorCode,
      }));
  }

  /** Get a user's per-bucket credit balances (credit buckets). Thin pass-through, no event emission. */
  async getBucketBalances(userId: string): Promise<BucketBalancesResult> {
    return await this.store.getBucketBalances(userId);
  }

  /**
   * Get remaining free allowance for the current billing period.
   *
   * Convenience wrapper that routes through the manager so callers never need
   * to reach past it into the raw store. Returns `null` when the subject has no
   * active allowance policy.
   *
   * Window calculation is database-owned and supports the full normalized
   * policy tuple, including timezone and arbitrary interval counts.
   */
  async checkAllowance(userId: string): Promise<AllowanceResult | null> {
    return await this.store.checkAllowance(userId);
  }

  /** Hold credits before work, release on work failure, and retry only settlement. */
  async runBilled<T>(
    userId: string,
    options: RunBilledOptions<T>,
  ): Promise<{ result: T; deduction: DeductionSuccess }> {
    const { settlementAttempts } = options;
    if (
      settlementAttempts !== undefined &&
      (!Number.isSafeInteger(settlementAttempts) || settlementAttempts < 1)
    ) {
      throw new RangeError("settlementAttempts must be a positive safe integer");
    }
    const operation = await this.beginBilledOperation(userId, options);

    let workResult: T;
    let actual: MetricsOrAmount;
    try {
      ({ result: workResult, actual } = await options.doWork());
    } catch (err) {
      try {
        await operation.release();
      } catch (releaseError) {
        this.logger.error("[CreditsService] failed to release lease after work failed", {
          leaseId: operation.leaseId,
          error: releaseError instanceof Error ? releaseError.message : String(releaseError),
        });
      }
      throw err;
    }

    // Never release after work succeeds. A settlement failure may be a
    // transient/unknown-commit outcome and is safe to replay with operationKey.
    const deduction = await retryBursarOperation(() => operation.settle(actual), {
      maxAttempts: settlementAttempts,
    });
    return { result: workResult, deduction };
  }

  /**
   * Begin a replay-safe billable operation that can span framework callbacks.
   *
   * The operation key is namespaced into distinct reserve and settle keys, so
   * replaying acquisition cannot acquire a second hold. These keys do not
   * deduplicate the caller's work or its external effects.
   */
  async beginBilledOperation(
    userId: string,
    options: BeginBilledOperationOptions,
  ): Promise<BilledOperation> {
    if (!identifier.safeParse(userId).success)
      throw new TypeError("userId must be a non-empty string");
    const operationKey = requireStableKey(options.operationKey, "operationKey");
    const { feature, metadata } = options;
    const lease = await this.reserve(userId, options.estimate ?? null, {
      operationType: options.operationType,
      ttl: options.ttl,
      feature,
      metadata,
      idempotencyKey: scopedStableKey(operationKey, "reserve"),
    });
    return this.resumeBilledOperation(userId, lease.leaseId, { operationKey, metadata });
  }

  resumeBilledOperation(
    userId: string,
    leaseId: string,
    options: ResumeBilledOperationOptions,
  ): BilledOperation {
    if (!identifier.safeParse(userId).success)
      throw new TypeError("userId must be a non-empty string");
    if (!identifier.safeParse(leaseId).success)
      throw new TypeError("leaseId must be a non-empty string");
    const operationKey = requireStableKey(options.operationKey, "operationKey");
    const { metadata } = options;
    const idempotencyKey = scopedStableKey(operationKey, "settle");
    return {
      userId,
      leaseId,
      operationKey,
      settle: (actual, override) =>
        this.settle(userId, leaseId, actual, {
          idempotencyKey,
          metadata: override ?? metadata,
        }),
      renew: async (ttl) => {
        await this.renew(userId, leaseId, ttl);
      },
      release: async () => {
        await this.release(userId, leaseId);
      },
    };
  }
}

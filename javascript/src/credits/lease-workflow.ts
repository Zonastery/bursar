import { ratedMeasures, ratedDimensions, callerMetadata } from "./rated-wire.js";
import { Decimal } from "decimal.js";
import { z } from "zod";
import { retryBursarOperation } from "../retry.js";
import type { NormalizedLogger } from "../shared/logger.js";
import type { CreditEventType } from "./events.js";
import { CatalogRuntime } from "./catalog-runtime.js";
import { isAmount, rejectNativeCreditAmount, toDecimal } from "./amount.js";
import { raiseLeaseError } from "./service-errors.js";
import { requireStableKey, scopedStableKey } from "../shared/idempotency.js";
import type {
  CanAffordOptions,
  BeginBilledOperationOptions,
  BilledOperation,
  MetricsOrAmount,
  PolicyPreset,
  ReserveOptions,
  ResumeBilledOperationOptions,
  RunBilledOptions,
  SettleOptions,
} from "./service-types.js";
import type { CreditStore } from "./store.js";
import type { StructuredObject } from "../shared/json.js";
import type {
  AllowanceResult,
  BillingMode,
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
  preset: PolicyPreset;
  overdraftFloor: Decimal | null;
  maxConcurrent: number | null;
  ttlSeconds: number;
}

interface LeaseHooks {
  emit(type: CreditEventType, userId: string, data?: StructuredObject): void;
  emitQuotaEvents(userId: string, idempotencyKey: string): Promise<void>;
  maybeLazyExpire(userId: string): Promise<void>;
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

  private expectedAdmissionPolicy(
    plan: GetUserPlanResult,
    operationType: string,
    billingModeOverride?: BillingMode | null,
  ) {
    const creditPolicy = plan.planId == null ? null : plan.creditPolicy;
    const planMode: BillingMode =
      plan.planId == null
        ? this.policy.preset === "overdraft"
          ? "overdraft"
          : "strict"
        : creditPolicy?.type === "credit_line"
          ? "overdraft"
          : "strict";
    const operationAdmission =
      plan.planId == null ? null : (plan.admission?.operations[operationType] ?? null);
    const billingMode = billingModeOverride ?? planMode;
    const floor =
      billingMode === "overdraft"
        ? (creditPolicy?.creditLimit?.negated() ?? this.policy.overdraftFloor ?? new Decimal(0))
        : new Decimal(0);
    return {
      billingMode,
      floor,
      maxConcurrent:
        plan.planId == null
          ? this.policy.maxConcurrent
          : (operationAdmission?.maxInFlight ?? plan.admission?.maxInFlight ?? null),
    };
  }

  /**
   * Atomically acquire a lease — the only authoritative admission control.
   *
   * Prices the estimate and delegates entitlement, quota, allowance, credit
   * policy, and concurrency enforcement to the database in one atomic call.
   */
  async reserve(
    userId: string,
    metricsOrAmount: MetricsOrAmount,
    options: ReserveOptions,
  ): Promise<LeaseSuccess> {
    return this.catalogRuntime.withFreshQuote(() =>
      this.reserveOnce(userId, metricsOrAmount, options),
    );
  }

  private async reserveOnce(
    userId: string,
    metricsOrAmount: MetricsOrAmount,
    options: ReserveOptions,
  ): Promise<LeaseSuccess> {
    rejectNativeCreditAmount(metricsOrAmount);
    const leaseIdempotencyKey = requireStableKey(options?.idempotencyKey);
    await this.hooks.maybeLazyExpire(userId);
    this.logger.debug("[CreditsService] reserve", {
      feature: options.feature,
      operationType: options.operationType,
    });
    const operationType =
      options.operationType ?? (isAmount(metricsOrAmount) ? "usage" : metricsOrAmount.operation);
    if (!isAmount(metricsOrAmount) && operationType !== metricsOrAmount.operation) {
      throw new TypeError("operationType must match the usage metrics operation");
    }
    const plan = await this.store.getUserPlan(userId);
    const expectedPolicy = this.expectedAdmissionPolicy(plan, operationType, options.billingMode);
    const priced = await this.catalogRuntime.costOf(metricsOrAmount, userId, null, plan);
    const minimum = options.estimatedAmount == null ? null : toDecimal(options.estimatedAmount);
    if (minimum?.lessThan(0)) throw new RangeError("estimatedAmount must be non-negative");
    const amount = minimum != null && minimum.greaterThan(priced.amount) ? minimum : priced.amount;
    const model = priced.model ?? options.model ?? null;
    const ttlSeconds = options.ttl != null ? options.ttl : this.policy.ttlSeconds;
    const feature = options.feature ?? null;
    const measures = isAmount(metricsOrAmount) ? {} : ratedMeasures(metricsOrAmount.measures);
    const dimensions = isAmount(metricsOrAmount) ? {} : ratedDimensions(metricsOrAmount.dimensions);
    const region = typeof dimensions.region === "string" ? dimensions.region : null;

    const result = await this.store.createLease(userId, amount, operationType, {
      idempotencyKey: leaseIdempotencyKey,
      expectedPricing: this.catalogRuntime.expectedPricing(plan, priced.catalogVersion),
      billingMode: expectedPolicy.billingMode,
      floor: expectedPolicy.floor,
      maxConcurrent: expectedPolicy.maxConcurrent,
      ttlSeconds,
      model,
      metadata: callerMetadata(options.metadata, !isAmount(metricsOrAmount)),
      feature,
      region,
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
      raiseLeaseError(result.error, userId, amount);
    }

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
   * De-clamped: bills the full actual cost even if it exceeds the lease hold
   * (overdraft). Emits ``credits.deducted``, then low-balance and overdraft
   * signals as applicable.
   */
  async settle(
    userId: string,
    leaseId: string,
    metricsOrAmount: MetricsOrAmount,
    options?: SettleOptions,
  ): Promise<DeductionSuccess> {
    rejectNativeCreditAmount(metricsOrAmount);
    const idempotencyKey =
      options?.idempotencyKey === undefined
        ? `lease:${leaseId}:settle`
        : requireStableKey(options.idempotencyKey);
    await this.hooks.maybeLazyExpire(userId);
    this.logger.debug("[CreditsService] settle", { leaseId });
    const feature = options?.feature ?? null;
    const { amount, model } = await this.catalogRuntime.costOf(metricsOrAmount, userId, leaseId);
    const measures = isAmount(metricsOrAmount) ? {} : ratedMeasures(metricsOrAmount.measures);
    const dimensions = isAmount(metricsOrAmount) ? {} : ratedDimensions(metricsOrAmount.dimensions);
    const region = typeof dimensions.region === "string" ? dimensions.region : null;

    // Build ledger metadata with caller fields first and protected system fields last.
    const txMeta: CreditMetadata = callerMetadata(options?.metadata, !isAmount(metricsOrAmount));
    if (!isAmount(metricsOrAmount)) {
      txMeta["operation"] = metricsOrAmount.operation;
      txMeta["measures"] = measures;
      txMeta["dimensions"] = dimensions;
      txMeta["breakdownTotal"] = amount.toFixed(6);
    }
    txMeta["idempotency_key"] = idempotencyKey;

    const result = await this.store.settleLease(userId, leaseId, amount, {
      idempotencyKey,
      feature,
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
      if (result.error === "expired_lease") {
        this.hooks.emit("credits.lease_expired", userId, { leaseId });
      }
      raiseLeaseError(result.error, userId, amount);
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
      raiseLeaseError(result.error, userId, new Decimal(0));
    }
    return result;
  }

  /**
   * Advisory affordability check — UI only, non-locking, and potentially stale.
   *
   * Never use this as an admission gate; only ``reserve`` is authoritative.
   */
  async canAfford(
    userId: string,
    metricsOrAmount: MetricsOrAmount,
    options?: CanAffordOptions,
  ): Promise<CanAffordResult> {
    return (await this.canAffordMany(userId, [{ metricsOrAmount, options }]))[0]!;
  }

  /** Shared non-locking snapshot for a batch of advisory quotes. */
  async canAffordMany(
    userId: string,
    requests: readonly { metricsOrAmount: MetricsOrAmount; options?: CanAffordOptions }[],
    planSnapshot?: GetUserPlanResult,
  ): Promise<CanAffordResult[]> {
    for (const { metricsOrAmount, options } of requests) {
      rejectNativeCreditAmount(metricsOrAmount);
      if (
        !isAmount(metricsOrAmount) &&
        options?.operationType != null &&
        options.operationType !== metricsOrAmount.operation
      ) {
        throw new TypeError("operationType must match the usage metrics operation");
      }
    }
    await this.hooks.maybeLazyExpire(userId);
    let plan: GetUserPlanResult;
    try {
      plan = planSnapshot ?? (await this.store.getUserPlan(userId));
    } catch (error) {
      if (requests.some(({ metricsOrAmount }) => !isAmount(metricsOrAmount))) throw error;
      const { available } = await this.store.getAvailable(userId);
      return await Promise.all(
        requests.map(async ({ metricsOrAmount }) => {
          const { amount: worstCase } = await this.catalogRuntime.costOf(metricsOrAmount);
          return {
            affordable: false,
            spendable: available,
            worstCase,
            reason: "policy_unavailable",
          };
        }),
      );
    }
    const [avail, allowance] = await Promise.all([
      this.store.getAvailable(userId),
      this.store.checkAllowance(userId).catch((error: unknown) => {
        this.logger.debug("[CreditsService] allowance fetch failed in canAfford", {
          error: error instanceof Error ? error.message : String(error),
        });
        return null;
      }),
    ]);
    const funds = avail.available.plus(allowance?.allowanceRemaining ?? new Decimal(0));
    const checks = new Map<string, Promise<boolean>>();
    return await Promise.all(
      requests.map(async ({ metricsOrAmount, options }) => {
        const feature = options?.feature ?? null;
        const { amount: worstCase } = await this.catalogRuntime.costOf(
          metricsOrAmount,
          userId,
          null,
          plan,
        );
        const operation =
          options?.operationType ??
          (isAmount(metricsOrAmount) ? "usage" : metricsOrAmount.operation);
        const expectedPolicy = this.expectedAdmissionPolicy(plan, operation, options?.billingMode);
        const spendable = funds.minus(expectedPolicy.floor);
        const deferred = plan.admission?.deferredSettlement ?? {};
        const isMappedOperation = Object.hasOwn(deferred, operation);
        const isDeferred = worstCase.isZero() && feature != null && deferred[operation] === feature;
        const isUnmappedFreeOperation =
          worstCase.isZero() && Object.keys(deferred).length > 0 && !isMappedOperation;
        const insufficientFunds = isDeferred
          ? funds.lte(0)
          : !isUnmappedFreeOperation && spendable.lt(worstCase);
        if (feature != null && planSnapshot) {
          const value = plan.entitlements[feature]?.value;
          if (value === null || value === undefined || value === false)
            return { affordable: false, spendable, worstCase, reason: "feature_not_entitled" };
        } else if (feature != null) {
          let check = checks.get(feature);
          if (!check) {
            check = this.store.checkFeature(userId, feature).then((result) => result.hasFeature);
            checks.set(feature, check);
          }
          if (!(await check))
            return { affordable: false, spendable, worstCase, reason: "feature_not_entitled" };
        }
        return {
          affordable: !insufficientFunds,
          spendable,
          worstCase,
          reason: insufficientFunds ? "insufficient_credits" : null,
        };
      }),
    );
  }

  /** Get a user's per-bucket credit balances (credit buckets). Thin pass-through, no event emission. */
  async getBucketBalances(userId: string): Promise<BucketBalancesResult> {
    await this.hooks.maybeLazyExpire(userId);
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
    const lease = await this.reserve(userId, options.estimate, {
      operationType: options.operationType,
      estimatedAmount: options.estimatedAmount,
      billingMode: options.billingMode,
      ttl: options.ttl,
      feature,
      metadata,
      idempotencyKey: scopedStableKey(operationKey, "reserve"),
    });
    return this.resumeBilledOperation(userId, lease.leaseId, { operationKey, feature, metadata });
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
    const { feature, metadata } = options;
    const idempotencyKey = scopedStableKey(operationKey, "settle");
    return {
      userId,
      leaseId,
      operationKey,
      settle: (actual, override) =>
        this.settle(userId, leaseId, actual, {
          idempotencyKey,
          feature,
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

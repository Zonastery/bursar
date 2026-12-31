import { Decimal } from "decimal.js";
import type { UsageMetrics } from "../metrics.js";
import type { CreditsService } from "./service.js";
import type { GetUserPlanResult } from "./types/catalog.js";

/** Inputs for one advisory entitlement. Keys may be chosen freely by the caller. */
export interface MeteredEntitlementDescriptor {
  feature: string;
  operation: string;
  quota?: { key: string; measure: string; units: Decimal.Value };
  /** Require the plan to map this operation to this feature for deferred settlement. */
  requireDeferredSettlement?: boolean;
  /** Price measured usage; omit for an unpriced, zero-hold operation. */
  metrics?: Omit<UsageMetrics, "operation">;
}

/** Describe a single fixed-price job using the standard jobs quota convention. */
export function fixedJobEntitlement(
  feature: string,
  operation = feature,
): MeteredEntitlementDescriptor {
  return {
    feature,
    operation,
    quota: { key: feature, measure: "jobs", units: 1 },
    metrics: { measures: { jobs: 1 }, dimensions: {} },
  };
}

/** Evaluate a count-based plan entitlement against an observed resource count. */
export function capacityEntitlement(
  value: GetUserPlanResult["entitlements"][string]["value"],
  current: number,
) {
  if (!Number.isSafeInteger(current) || current < 0)
    throw new RangeError("current must be a nonnegative safe integer");
  const limit = typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : 0;
  const remaining = Math.max(0, limit - current);
  return { allowed: remaining > 0, limit, remaining };
}

export interface MeteredEntitlement {
  allowed: boolean;
  reason: "not_entitled" | "quota_exceeded" | "insufficient_credits" | null;
  limit: Decimal | null;
  remaining: Decimal | null;
  resetsAt: string | null;
  cost: Decimal;
  quotaUnits: Decimal;
}

export interface MeteredEntitlementsResult<K extends string> {
  plan: GetUserPlanResult;
  /** Nonnegative advisory spendable funds; admission remains authoritative. */
  available: Decimal;
  features: Record<K, MeteredEntitlement>;
}

/** Calculate a non-locking snapshot for display, never an authorization decision. */
export async function previewMeteredEntitlements<K extends string>(
  credits: Pick<CreditsService, "getUserPlan" | "getQuotaState" | "canAffordMany">,
  userId: string,
  descriptors: Record<K, MeteredEntitlementDescriptor>,
): Promise<MeteredEntitlementsResult<K>> {
  const [plan, quotas] = await Promise.all([
    credits.getUserPlan(userId),
    credits.getQuotaState(userId),
  ]);
  // SAFETY: Object.entries preserves exactly the descriptor keys and values supplied above.
  const descriptorsByKey = Object.entries(descriptors) as [K, MeteredEntitlementDescriptor][];
  const enabled = (descriptor: MeteredEntitlementDescriptor) =>
    plan.entitlements[descriptor.feature]?.value === true &&
    plan.operationAccess !== "none" &&
    (plan.operationAccess !== "listed" || plan.allowedOperations.includes(descriptor.operation)) &&
    (!descriptor.requireDeferredSettlement ||
      plan.admission?.deferredSettlement?.[descriptor.operation] === descriptor.feature);
  const requests = descriptorsByKey.filter(([, descriptor]) => enabled(descriptor));
  const results = await credits.canAffordMany(
    userId,
    [
      { metricsOrAmount: new Decimal(0) },
      ...requests.map(([, descriptor]) => ({
        metricsOrAmount: descriptor.metrics
          ? { ...descriptor.metrics, operation: descriptor.operation }
          : new Decimal(0),
        options: { operationType: descriptor.operation, feature: descriptor.feature },
      })),
    ],
    plan,
  );
  if (results.some((result) => result.reason === "policy_unavailable")) {
    throw new Error("Credit policy is unavailable");
  }
  const quotes = new Map(requests.map(([key], index) => [key, results[index + 1]!]));
  const entries = descriptorsByKey.map(([key, descriptor]): [K, MeteredEntitlement] => {
    const quote = quotes.get(key);
    const quota =
      descriptor.quota &&
      quotas.find(
        (item) =>
          item.quotaKey === descriptor.quota!.key &&
          item.operation === descriptor.operation &&
          item.measure === descriptor.quota!.measure &&
          item.enforcement === "block",
      );
    const quotaUnits = new Decimal(descriptor.quota?.units ?? 1);
    if (!quotaUnits.isFinite() || quotaUnits.lt(0))
      throw new RangeError("quota units must be nonnegative");
    const reason =
      !enabled(descriptor) || quote?.reason === "feature_not_entitled"
        ? "not_entitled"
        : quota && quota.remaining.lt(quotaUnits)
          ? "quota_exceeded"
          : !quote?.affordable
            ? "insufficient_credits"
            : null;
    return [
      key,
      {
        allowed: reason === null,
        reason,
        limit: quota?.limit ?? null,
        remaining: quota?.remaining ?? null,
        resetsAt: quota?.windowEnd ?? null,
        cost: quote?.worstCase ?? new Decimal(0),
        quotaUnits,
      },
    ];
  });
  return {
    plan,
    available: Decimal.max(0, results[0]!.spendable),
    // SAFETY: entries contains exactly one result for every descriptor key.
    features: Object.fromEntries(entries) as Record<K, MeteredEntitlement>,
  };
}

/** Reason a zero-based repeated fixed-cost job cannot be admitted, for display only. */
export function meteredEntitlementReasonAt(
  entitlement: MeteredEntitlement,
  available: Decimal.Value,
  offset: number,
): MeteredEntitlement["reason"] {
  if (!Number.isSafeInteger(offset) || offset < 0)
    throw new RangeError("offset must be a nonnegative safe integer");
  if (entitlement.reason === "not_entitled" || entitlement.reason === "quota_exceeded")
    return entitlement.reason;
  if (
    entitlement.remaining !== null &&
    entitlement.remaining.lt(entitlement.quotaUnits.mul(offset + 1))
  )
    return "quota_exceeded";
  if (entitlement.reason === "insufficient_credits") return "insufficient_credits";
  if (entitlement.cost.gt(0) && new Decimal(available).lt(entitlement.cost.mul(offset + 1)))
    return "insufficient_credits";
  return null;
}

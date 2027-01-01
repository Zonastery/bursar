import { Decimal } from "decimal.js";
import { ConfigError } from "../errors.js";
import type { UsageMetrics } from "../metrics.js";
import type { CreditsService } from "./service.js";
import type { GetUserPlanResult } from "./types/catalog.js";

/** An operation to preview for display; omitting metrics leaves its cost unknown. */
export interface MeteredEntitlementDescriptor {
  operation: string;
  feature?: string | null;
  metrics?: Omit<UsageMetrics, "operation">;
}

/** Describe a fixed-price job. */
export function fixedJobEntitlement(
  operation: string,
  feature?: string | null,
): MeteredEntitlementDescriptor {
  return { operation, feature, metrics: {} };
}

/** Evaluate a count-based entitlement against the current resource count. */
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
  reason: "not_entitled" | "quota_exceeded" | "insufficient_credits" | "concurrency_limit" | null;
  limit: Decimal | null;
  remaining: Decimal | null;
  resetsAt: string | null;
  cost: Decimal | null;
  quotaUnits: Decimal;
}

export interface MeteredEntitlementsResult<K extends string> {
  plan: GetUserPlanResult;
  /** Spendable credits from the admission preview. */
  available: Decimal;
  features: Record<K, MeteredEntitlement>;
}

/** Return a snapshot for display, never an authorization decision. */
export async function previewMeteredEntitlements<K extends string>(
  credits: Pick<CreditsService, "getUserPlan" | "getQuotaState" | "canAffordMany">,
  userId: string,
  descriptors: Record<K, MeteredEntitlementDescriptor>,
): Promise<MeteredEntitlementsResult<K>> {
  // SAFETY: Object.entries preserves the supplied descriptor keys and values.
  const entries = Object.entries(descriptors) as [K, MeteredEntitlementDescriptor][];
  const requests = entries.map(([, descriptor]) => ({
    estimate: descriptor.metrics
      ? { ...descriptor.metrics, operation: descriptor.operation }
      : null,
    operationType: descriptor.operation,
    feature: descriptor.feature,
  }));
  const [plan, quotas, quotes] = await Promise.all([
    credits.getUserPlan(userId),
    credits.getQuotaState(userId),
    credits.canAffordMany(
      userId,
      requests.length ? requests : [{ estimate: "0", operationType: "usage" }],
    ),
  ]);
  const features = entries.map(([key, descriptor], index): [K, MeteredEntitlement] => {
    const quote = quotes[index]!;
    let reason: MeteredEntitlement["reason"];
    switch (quote.reason) {
      case null:
        reason = null;
        break;
      case "feature_not_entitled":
      case "operation_not_allowed":
        reason = "not_entitled";
        break;
      case "quota_exceeded":
      case "insufficient_credits":
      case "concurrency_limit":
        reason = quote.reason;
        break;
      default:
        throw new ConfigError(`Invalid entitlement descriptor '${key}': ${quote.reason}`);
    }
    const candidates = quotas
      .filter((quota) => quota.operation === descriptor.operation && quota.enforcement === "block")
      .map((quota) => {
        const measure = descriptor.metrics?.measures?.[quota.measure];
        const units = new Decimal(measure == null ? 1 : String(measure));
        if (!units.isFinite() || units.lt(0))
          throw new ConfigError(`Invalid quota units in entitlement descriptor '${key}'`);
        return { quota, units };
      })
      .filter(({ units }) => units.gt(0));
    candidates.sort((a, b) =>
      a.quota.remaining.div(a.units).comparedTo(b.quota.remaining.div(b.units)),
    );
    const selected = candidates[0];
    return [
      key,
      {
        allowed: quote.affordable,
        reason,
        limit: selected?.quota.limit ?? null,
        remaining: selected?.quota.remaining ?? null,
        resetsAt: selected?.quota.windowEnd ?? null,
        cost: quote.cost,
        quotaUnits: selected?.units ?? new Decimal(1),
      },
    ];
  });
  return {
    plan,
    available: quotes[0]!.spendable,
    // SAFETY: features has exactly one entry for each descriptor key.
    features: Object.fromEntries(features) as Record<K, MeteredEntitlement>,
  };
}

/** Estimate why a zero-based repeated use would be denied, for display only. */
export function meteredEntitlementReasonAt(
  entitlement: MeteredEntitlement,
  available: Decimal.Value,
  offset: number,
): MeteredEntitlement["reason"] {
  if (!Number.isSafeInteger(offset) || offset < 0)
    throw new RangeError("offset must be a nonnegative safe integer");
  if (
    entitlement.reason === "not_entitled" ||
    entitlement.reason === "quota_exceeded" ||
    entitlement.reason === "concurrency_limit"
  )
    return entitlement.reason;
  if (
    entitlement.remaining !== null &&
    entitlement.remaining.lt(entitlement.quotaUnits.mul(offset + 1))
  )
    return "quota_exceeded";
  if (entitlement.reason === "insufficient_credits") return "insufficient_credits";
  if (
    entitlement.cost !== null &&
    entitlement.cost.gt(0) &&
    new Decimal(available).lt(entitlement.cost.mul(offset + 1))
  )
    return "insufficient_credits";
  return null;
}

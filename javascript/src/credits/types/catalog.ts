import type { Decimal } from "decimal.js";
import type { JsonObject } from "../../shared/json.js";

export interface CatalogRevision {
  id: string;
  config: JsonObject;
  version: number;
}

export interface CatalogRevisionSummary {
  id: string;
  version: number;
  label: string | null;
  active: boolean;
  createdAt: string;
}

export interface CatalogRolloutPreview {
  planKey: string;
  change: "new" | "changed" | "unchanged" | "removed";
  accounts: number;
  affected: number;
  pinned: number;
  rollout: import("../../config/types.js").PlanRolloutStrategy | null;
}

export interface PlanAllowancePolicy {
  amount: Decimal;
  priority: number;
  resetUnit: "second" | "minute" | "hour" | "day" | "week" | "month" | "year";
  resetCount: number;
  resetAnchor: "calendar" | "plan_assignment" | "rolling";
  resetTimezone: string;
}

export interface PlanConcurrency {
  maxInFlight: number | null;
  operations: Record<string, number>;
}

export interface AllowanceResult {
  planId: string;
  allowanceRemaining: Decimal;
  allowanceTotal: Decimal;
  periodStart: string;
  periodEnd: string;
}

export interface GetUserPlanResult {
  userId: string;
  planId: string | null;
  planKey: string | null;
  planLabel: string | null;
  allowance: PlanAllowancePolicy | null;
  entitlements: Record<string, { value: unknown }>;
  rateCard: string | null;
  creditLine: Decimal | null;
  concurrency: PlanConcurrency | null;
  allowedOperations: string[];
  operationAccess: "all" | "none" | "listed" | null;
  planAssignedAt: Date | null;
  subscriptionId: string | null;
  catalogRevisionPinned: boolean;
  catalogVersion: number | null;
}

export interface SetUserPlanResult {
  userId: string;
  planId: string;
  planKey: string;
  planAssignedAt: Date;
  assignmentState: "applied" | "scheduled";
}

export interface UnsetUserPlanResult {
  userId: string;
}

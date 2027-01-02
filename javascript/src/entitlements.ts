/** Wire format for advisory previews. Credit and operation quota values are exact decimal strings. */
export interface OperationAccess {
  allowed: boolean;
  reason: "not_entitled" | "quota_exceeded" | "insufficient_credits" | "concurrency_limit" | null;
  cost: string | null;
  remaining: string | null;
  limit: string | null;
  resetsAt: string | null;
}

export interface BooleanAccess {
  allowed: boolean;
  reason: "not_entitled" | null;
}

export interface CapacityAccess {
  allowed: boolean;
  reason: "capacity_exceeded" | null;
  current: number;
  limit: number;
  remaining: number;
  resetsAt: null;
}

export type Entitlement = OperationAccess | BooleanAccess | CapacityAccess;
export type CapacityCounter = (userId: string) => number | Promise<number>;
export interface EntitlementOptions {
  counters?: Record<string, CapacityCounter>;
  /** Use active catalog public exposure definitions with the assigned revision's policy. */
  exposureCatalog?: "assigned" | "active";
}
export interface EntitlementSnapshot {
  plan: string;
  credits: { available: string };
  features: Record<string, Entitlement>;
}

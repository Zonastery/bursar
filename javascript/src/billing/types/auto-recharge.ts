import type { Decimal } from "decimal.js";

export const AUTO_RECHARGE_STATES = ["disabled", "active", "paused"] as const;
export type BillingAutoRechargeState = (typeof AUTO_RECHARGE_STATES)[number];
export type BillingAutoRechargeAttemptState =
  | "claimed"
  | "processing"
  | "unknown"
  | "succeeded"
  | "failed"
  | "action_required";
export type AutoRechargeDecision =
  | "disabled"
  | "paused"
  | "terms_changed"
  | "already_processing"
  | "above_threshold"
  | "cooling_down"
  | "limit_reached"
  | "due";

export interface BillingAutoRechargeAttempt {
  id: string;
  userId: string;
  provider: string;
  providerProductId: string;
  quantity: number;
  quotedAmountMinor: number;
  taxBehavior: "inclusive" | "exclusive" | "unspecified";
  currency: string;
}

export interface BillingAutoRechargeStatus {
  enabled: boolean;
  state: BillingAutoRechargeState;
  /** Database decision describing whether a recharge is due or blocked. */
  decision: AutoRechargeDecision;
  provider: string;
  providerProductId: string;
  thresholdCredits: Decimal;
  topupKey: string;
  quantity: number;
  maxRecharges: number;
  windowStart: string;
  windowEnd: string;
  rechargesInWindow: number;
  /** Pause reason, or terms_changed when the enrollment no longer matches the catalog. */
  suspendedReason: string | null;
  pendingAttemptId: string | null;
}

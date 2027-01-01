import type { BillingOfferInterval, ProviderRef } from "./common.js";
import type { JsonObject } from "../../shared/json.js";

/** Durable result returned by the atomic subscription entitlement fence. */
export type SubscriptionEntitlementOutcome = "applied" | "revoked" | "preserved" | "stale";

export const SUBSCRIPTION_STATUS = {
  ACTIVE: "active",
  TRIALING: "trialing",
  CANCELED: "canceled",
  INCOMPLETE: "incomplete",
  PAST_DUE: "past_due",
  INCOMPLETE_EXPIRED: "incomplete_expired",
  UNPAID: "unpaid",
  PAUSED: "paused",
  EXPIRED: "expired",
} as const;

export type BillingSubscriptionStatus =
  (typeof SUBSCRIPTION_STATUS)[keyof typeof SUBSCRIPTION_STATUS];

/** A second subscription for the same provider would conflict with these states. */
export const BLOCKING_SUBSCRIPTION_STATUSES: ReadonlySet<BillingSubscriptionStatus> = new Set([
  SUBSCRIPTION_STATUS.ACTIVE,
  SUBSCRIPTION_STATUS.TRIALING,
  SUBSCRIPTION_STATUS.PAST_DUE,
  SUBSCRIPTION_STATUS.INCOMPLETE,
]);

export interface BillingSubscriptionInfo {
  providerSubscriptionId: string;
  /** Whether this financial event pays for a subscription cycle. */
  cyclePayment?: boolean;
  status?: BillingSubscriptionStatus | null;
  cancelAtPeriodEnd?: boolean | null;
  periodStart?: string | null;
  periodEnd?: string | null;
  trialEnd?: string | null;
  /** False when the provider only guesses whether an active subscription is in trial. */
  trialReported?: boolean;
  cancelAt?: string | null;
  endedAt?: string | null;
  refs?: ProviderRef | null;
  interval?: string | null;
  intervalCount?: number | null;
}

export interface BillingSubscriptionState {
  /** Claimed event proving an equal-time financial transition, when applicable. */
  billingEventId?: string | null;
  cycleGrantCredits?: import("decimal.js").Decimal | null;
  subscriptionId?: string | null;
  userId: string;
  provider: string;
  providerSubscriptionId: string;
  providerCustomerId?: string | null;
  offerId?: string | null;
  offerKey?: string | null;
  planId?: string | null;
  plan?: string | null;
  planRank?: number | null;
  status: BillingSubscriptionStatus;
  currentPeriodStart?: string | null;
  currentPeriodEnd?: string | null;
  trialEnd?: string | null;
  cancelAt?: string | null;
  endedAt?: string | null;
  graceEndsAt?: string | null;
  graceExpiredAt?: string | null;
  providerUpdatedAt: string;
  cancelAtPeriodEnd: boolean;
  interval?: string | null;
  intervalCount?: number | null;
  metadata?: JsonObject | null;
}

export type BillingSubscriptionChangeState =
  | "awaiting_payment"
  | "scheduled"
  | "applied"
  | "failed"
  | "canceled";

export interface BillingSubscriptionOfferContext {
  offerId: string;
  offerKey: string;
  planId: string;
  plan: string;
  interval: BillingOfferInterval;
  intervalCount: number;
}

export interface BillingSubscriptionChange {
  id: string;
  subscriptionId: string;
  fromOfferId: string;
  toOfferId: string;
  fromOffer: BillingSubscriptionOfferContext;
  toOffer: BillingSubscriptionOfferContext;
  effectiveAt: string | null;
  effective: "immediate" | "renewal";
  state: BillingSubscriptionChangeState;
  prorationBehavior: "provider_default" | "invoice_immediately" | "none";
  idempotencyKey: string;
  region?: string | null;
  quoteFingerprint?: string | null;
  created?: boolean;
  providerOperationId?: string | null;
  errorMessage?: string | null;
}

export interface BillingSubscriptionChangeInput {
  provider: string;
  providerSubscriptionId: string;
  toOfferId: string;
  /** Trusted ISO region used to evaluate availability. */
  region?: string;
  quoteFingerprint?: string;
  effectiveAt: string;
  effective: "immediate" | "renewal";
  idempotencyKey: string;
  prorationBehavior?: "provider_default" | "invoice_immediately" | "none";
}

export type CheckoutIntentStatus = "open" | "completed" | "failed" | "expired";

export interface CheckoutIntent {
  id: string;
  subjectId: string;
  provider: string;
  checkoutKind: "subscription" | "credit_topup";
  productKey: string;
  requestDigest: string;
  providerCustomerId?: string | null;
  status: CheckoutIntentStatus;
  providerSessionId?: string | null;
  checkoutUrl?: string | null;
  expiresAt: string;
}

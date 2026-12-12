import type { Decimal } from "decimal.js";
import type { JsonObject } from "../shared/json.js";
import type { BillingService } from "./billing-service.js";
import type {
  BillingAutoRechargeAttemptState,
  BillingEvent,
  BillingEventResult,
  BillingSubscriptionChange,
} from "./types/index.js";

export interface CheckoutIntentCreate {
  subjectId: string;
  accountId?: string;
  provider: string;
  operationKey: string;
  checkoutKind: "subscription" | "credit_topup";
  productKey: string;
  region?: string;
  requestDigest: string;
  providerCustomerId?: string | null;
  expiresAt: string;
  expectedRevisionId?: string;
}

export interface CheckoutIntentUpdate {
  status?: "open" | "completed" | "failed" | "expired";
  providerSessionId?: string | null;
  checkoutUrl?: string | null;
  /** Bind a webhook transition to the provider and financial account. */
  expectedOwner?: { provider: string; accountId: string };
}

export interface BillingSubscriptionChangeUpdate {
  state?: BillingSubscriptionChange["state"];
  providerOperationId?: string | null;
  errorMessage?: string | null;
}

export interface BillingSubscriptionConflictCreate {
  userId?: string | null;
  provider: string;
  duplicateSubscriptionId: string;
  existingSubscriptionId?: string | null;
  eventId?: string | null;
  metadata?: JsonObject;
}

export interface BillingPaymentUpsert {
  billingEventId?: string | null;
  provider: string;
  providerPaymentId: string;
  providerInvoiceId?: string | null;
  topupId?: string | null;
  userId: string;
  amountMinor: number;
  taxMinor: number;
  currency: string;
  purpose: "subscription" | "credit_topup";
  status: "pending" | "succeeded" | "failed" | "canceled";
  providerUpdatedAt: string;
  metadata?: JsonObject | null;
}

export interface BillingCreditGrantCreate {
  paymentId?: string | null;
  subscriptionId?: string | null;
  topupId?: string | null;
  configuredCredits: Decimal;
  quantity: number;
  billingEventId?: string | null;
}

export interface BillingRefundUpsert {
  provider: string;
  providerRefundId: string;
  providerPaymentId: string;
  userId: string;
  amountMinor: number;
  currency: string;
  reason?: string | null;
  status: "pending" | "succeeded" | "failed" | "canceled";
  providerUpdatedAt: string;
  metadata?: JsonObject | null;
}

export interface BillingInvoiceUpsert {
  provider: string;
  providerInvoiceId: string;
  providerSubscriptionId?: string | null;
  userId: string;
  status: "draft" | "open" | "paid" | "void" | "uncollectible";
  amountPaidMinor: number;
  amountDueMinor: number;
  currency: string;
  periodStart?: string | null;
  periodEnd?: string | null;
  metadata?: JsonObject | null;
  providerUpdatedAt: string;
}

export interface BillingDisputeUpsert {
  provider: string;
  providerDisputeId: string;
  providerPaymentId: string;
  status: "needs_response" | "under_review" | "won" | "lost" | "closed";
  reason?: string | null;
  metadata?: JsonObject | null;
  providerUpdatedAt: string;
}

export interface AutoRechargeAttemptClaim {
  userId: string;
  idempotencyKey: string;
  expectedProductId: string;
  expectedQuantity: number;
  expectedTopupKey: string;
}

export interface AutoRechargeAttemptUpdate {
  id: string;
  state: BillingAutoRechargeAttemptState;
  providerAttemptId?: string | null;
  failureCode?: string | null;
  failureMessage?: string | null;
  metadata?: JsonObject;
}

export interface AutoRechargeProviderPaymentUpdate {
  provider: string;
  providerPaymentId: string;
  expectedAttemptId?: string;
  expectedUserId?: string;
  state: BillingAutoRechargeAttemptState;
  failureCode?: string | null;
  failureMessage?: string | null;
}

/** Boundary used by payment providers to submit normalized lifecycle events. */
export interface BillingEventSink {
  ingestBillingEvent(event: BillingEvent): Promise<BillingEventResult>;
}

/** Application-facing billing capability exposed by Bursar. */
export type BillingCapability = Pick<BillingService, keyof BillingService>;

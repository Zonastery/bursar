import type { Decimal } from "decimal.js";
import type { ProviderRef } from "./common.js";
import type { JsonObject } from "../../shared/json.js";

export interface BillingCustomerInfo {
  providerCustomerId?: string | null;
  email?: string | null;
}

export interface BillingCustomerRecord {
  provider: string;
  providerCustomerId: string;
}

export interface BillingInvoiceInfo {
  providerInvoiceId: string;
  status: "draft" | "open" | "paid" | "void" | "uncollectible";
  amountPaidMinor: number;
  amountDueMinor: number;
  currency: string;
  periodStart?: string | null;
  periodEnd?: string | null;
}

/** Persisted invoice document returned from account-level billing queries. */
export interface BillingInvoiceRecord extends BillingInvoiceInfo {
  provider: string;
  createdAt?: string;
}

export interface BillingInvoiceCursor {
  sortAt: string;
  id: string;
}

export interface ListBillingInvoicesOptions {
  limit?: number;
  cursor?: BillingInvoiceCursor | null;
}

export interface BillingInvoicePage {
  items: BillingInvoiceRecord[];
  nextCursor: BillingInvoiceCursor | null;
}

export interface BillingPaymentInfo {
  providerPaymentId: string;
  /** Amount received excluding tax, in the payment currency's minor units. */
  amountMinor: number;
  /** Tax included in the customer charge, in minor units. */
  taxMinor: number;
  currency: string;
  refs?: ProviderRef | null;
  purpose: "subscription" | "credit_topup";
  status: "pending" | "succeeded" | "failed" | "canceled";
}

/** Persisted payment state used by billing lifecycle handlers. */
export interface BillingPaymentRecord {
  id: string;
  provider: string;
  providerPaymentId: string;
  providerInvoiceId: string | null;
  userId: string;
  amountMinor: number;
  taxMinor: number;
  currency: string;
  purpose: "subscription" | "credit_topup";
  status:
    | "pending"
    | "requires_action"
    | "succeeded"
    | "failed"
    | "canceled"
    | "refunded"
    | "partially_refunded"
    | "disputed";
  providerUpdatedAt: string;
  metadata: JsonObject;
}

/** Result of posting a billing grant to the credit ledger. */
export interface BillingCreditPostingResult {
  ledgerEntryId: string | null;
  balanceAfter: Decimal | null;
  replayed: boolean;
  errorCode: string | null;
}

export interface BillingRefundInfo {
  providerRefundId: string;
  providerPaymentId: string;
  amountMinor: number;
  currency: string;
  reason?: string | null;
  status: "pending" | "succeeded" | "failed" | "canceled";
}

export interface BillingDisputeInfo {
  providerDisputeId: string;
  providerPaymentId: string;
  status: "needs_response" | "under_review" | "won" | "lost" | "closed";
  reason?: string | null;
}

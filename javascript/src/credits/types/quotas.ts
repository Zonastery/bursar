import type { Decimal } from "decimal.js";

export interface CheckFeatureResult {
  userId: string;
  feature: string;
  value: unknown;
  hasFeature: boolean;
}

export interface QuotaState {
  userId: string;
  quotaKey: string;
  operation: string;
  measure: string;
  limit: Decimal;
  consumed: Decimal;
  reserved: Decimal;
  remaining: Decimal;
  overage: Decimal;
  enforcement: "block" | "allow";
  windowStart: string;
  windowEnd: string;
  emitAtPercent: number[];
}

export interface QuotaEvent {
  eventId: string;
  quotaKey: string;
  operation: string;
  measure: string;
  eventType: "threshold" | "blocked";
  thresholdPercent: number | null;
  idempotencyKey: string;
  usageChargeId: string | null;
  createdAt: string;
}

export interface ListQuotaEventsOptions {
  /** Use the returned createdAt string to retain microseconds; Date is millisecond precision. */
  after?: string | Date | null;
  afterId?: string | null;
  limit?: number;
  idempotencyKey?: string | null;
}

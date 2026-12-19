import type { Decimal } from "decimal.js";

import type { UsageMetrics } from "../metrics.js";
import type { Logger } from "../shared/logger.js";
import type { Instrumentation } from "../telemetry/index.js";
import type { CreditEvent } from "./events.js";
import type {
  BillingMode,
  CreditMetadata,
  DeductionSuccess,
  UsageAnalyticsStore,
  UsageChargeStore,
} from "./types/index.js";

export type PolicyPreset = "strict_prepaid" | "overdraft";
/** Exact decimal credit input. Native numbers are intentionally excluded. */
export type ExactAmount = Decimal | string;
export type MetricsOrAmount = UsageMetrics | ExactAmount;

export interface PostDeductionContext {
  userId: string;
  source: "deduct" | "settle" | "raw";
  deduction: DeductionSuccess;
}

export interface LowBalanceConfig {
  thresholds?: ExactAmount[] | null;
  onTrigger?: ((event: CreditEvent) => void | Promise<void>) | null;
}

export interface CreditsServiceOptions {
  logger?: Logger | null;
  /** Explicit telemetry implementation; falls back to Bursar's no-op registry. */
  instrumentation?: Instrumentation | null;
  /**
   * Optional read-only analytics backend. Defaults to the credit store, which
   * keeps PostgreSQL as the zero-infrastructure behavior.
   */
  analytics?: UsageAnalyticsStore | null;
  /** Optional usage-history backend. Defaults to the credit store. */
  usageStore?: UsageChargeStore | null;
  /** Fallback credit policy for subjects without a plan assignment. */
  policy?: PolicyPreset;
  /** Planless-subject floor used with the `overdraft` fallback. */
  overdraftFloor?: ExactAmount | null;
  /** Planless-subject admission limit fallback. */
  maxConcurrent?: number | null;
  /**
   * Edge-triggered low-balance thresholds and optional non-blocking handler.
   * Defaults to zero when omitted.
   */
  lowBalance?: LowBalanceConfig | null;
  /** Default lease TTL in seconds. Defaults to 600. */
  defaultTtlSeconds?: number;
  /** Sweep a subject's expired credits before balance-sensitive operations. */
  lazyExpiry?: boolean;
  /**
   * Catalog TTL in milliseconds. Zero disables expiry. Missing or invalidated
   * catalogs still load on demand. Concurrent reads share one request. Defaults to 300,000.
   */
  catalogCacheTtlMs?: number;
  /**
   * Awaited after a committed, non-replayed deduction. Hook failures are
   * isolated from the committed credit charge.
   */
  postDeduction?: ((context: PostDeductionContext) => void | Promise<void>) | null;
}

export interface AddCreditsOptions {
  type?: string;
  metadata?: CreditMetadata | null;
  expiresAt?: Date | null;
  /** Target credit bucket; omitted resolves to the catalog's default bucket. */
  bucket?: string | null;
  /** Stable replay key for the ledger mutation. */
  idempotencyKey: string;
}

export interface DeductCreditsOptions {
  entryType?: string;
  bucket?: string | null;
  metadata?: CreditMetadata | null;
  /** Stable replay key for the ledger mutation. */
  idempotencyKey: string;
}

export interface DeductOptions {
  idempotencyKey: string;
  metadata?: CreditMetadata | null;
  /** Entitlement feature required for this operation. */
  feature?: string | null;
}

export type DeductFlatJobOptions = DeductOptions;

export interface RecordUsageOptions {
  idempotencyKey: string;
  metadata?: CreditMetadata | null;
}

/** Replay-safe reversal of a previously recorded usage charge. */
export interface ReverseUsageChargeOptions {
  idempotencyKey: string;
  reason?: string;
  metadata?: CreditMetadata | null;
}

export interface RefundCreditsOptions {
  amount?: ExactAmount;
  reason?: string;
  metadata?: CreditMetadata | null;
  idempotencyKey: string;
}

export type DeductTeamOptions = RecordUsageOptions;

export interface ReserveOptions {
  /** Optional non-negative minimum reservation, independent of usage measures. */
  estimatedAmount?: ExactAmount | null;
  /** Caller-stable replay-safe acquisition key. */
  idempotencyKey: string;
  operationType?: string;
  billingMode?: BillingMode | null;
  ttl?: number | null;
  metadata?: CreditMetadata | null;
  feature?: string | null;
  /** Model tag used when reserving a raw amount instead of usage metrics. */
  model?: string | null;
}

export interface SettleOptions {
  idempotencyKey?: string;
  metadata?: CreditMetadata | null;
  /** Entitlement key supplied at reserve time. */
  feature?: string | null;
}

export interface CanAffordOptions {
  feature?: string | null;
  billingMode?: BillingMode | null;
  operationType?: string;
}

export interface GrantSubscriptionCycleOptions {
  bucket?: string;
  expiresAt?: Date;
  idempotencyKey: string;
  metadata?: CreditMetadata | null;
}

export interface ResumeBilledOperationOptions {
  /** Stable key for the complete reserve/settle operation. */
  operationKey: string;
  feature?: string | null;
  metadata?: CreditMetadata | null;
}

export interface BeginBilledOperationOptions extends ResumeBilledOperationOptions {
  estimate: MetricsOrAmount;
  estimatedAmount?: ExactAmount | null;
  operationType?: string;
  billingMode?: BillingMode | null;
  ttl?: number | null;
}

export interface RunBilledOptions<T> extends BeginBilledOperationOptions {
  /** Work can run again on replay. Give external effects their own idempotency keys. */
  doWork: () => Promise<{ result: T; actual: MetricsOrAmount }>;
  /** Settlement attempts for SDK-classified transient failures. Defaults to 3. */
  settlementAttempts?: number;
}

export interface BilledOperation {
  readonly userId: string;
  readonly leaseId: string;
  readonly operationKey: string;
  settle(actual: MetricsOrAmount, metadata?: CreditMetadata | null): Promise<DeductionSuccess>;
  renew(ttl?: number | null): Promise<void>;
  release(): Promise<void>;
}

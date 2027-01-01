import type { Decimal } from "decimal.js";
import type { JsonObject } from "../shared/json.js";
import { CapabilityNotSupportedError } from "../errors.js";
import type {
  AccountCreatedInput,
  AccountCreatedResult,
  AddCreditsResult,
  AggregateStats,
  AllowanceResult,
  AvailableResult,
  BalanceResult,
  BucketBalancesResult,
  CheckFeatureResult,
  CreditMetadata,
  DailySpendRow,
  DeductionResult,
  DeductWithAllowanceOptions,
  ExpectedPricingContext,
  ExecuteGrantProgramRequest,
  GrantProgramAwardResult,
  GetUserPlanResult,
  ListQuotaEventsOptions,
  QuotaEvent,
  QuotaState,
  LeaseResult,
  LeasePricingContext,
  ListLedgerEntriesOptions,
  ListUsageChargesOptions,
  ListUsageEntriesOptions,
  LedgerPage,
  UsageChargePage,
  UsageRecordResult,
  CatalogRevisionSummary,
  CatalogRevision,
  RefundResult,
  RevokeCreditsResult,
  ReleaseResult,
  SetUserPlanResult,
  UnsetUserPlanResult,
  SpendByModelRow,
  SpendByUserRow,
  SweepResult,
  TopUserRow,
  LedgerEntry,
  OperationReceipt,
  UsageChargeReversal,
} from "./types/index.js";
import type { BursarConfigData, PlanRolloutStrategy } from "../config.js";
import type { CatalogRolloutPreview } from "./types/catalog.js";
import type { ProviderEnvironment } from "../providers/environment.js";
import type {
  AddCreditsOptions,
  RefundCreditsOptions,
  ReverseUsageChargeOptions,
} from "./service-types.js";

export interface OperationUsageOptions {
  /** Entitlement feature that must be enabled for the operation. */
  feature?: string | null;
  model?: string | null;
  region?: string | null;
  measures?: Record<string, string | number | boolean | Decimal.Value> | null;
  dimensions?: Record<string, string | number | boolean | Decimal.Value> | null;
}

/** Options for atomically acquiring a lease. */
export interface CreateLeaseOptions
  extends
    Pick<OperationUsageOptions, "feature" | "measures" | "dimensions">,
    ExpectedPricingContext {
  /**
   * Replay-safe acquisition key. The same operation and feature reuse the
   * lease; a released or expired lease can be admitted again. Conflicting
   * operation or feature values are rejected.
   */
  idempotencyKey: string;
  ttlSeconds?: number;
  metadata?: CreditMetadata | null;
}

/** Options for charging the actual cost against a lease. */
export interface SettleLeaseOptions extends Omit<OperationUsageOptions, "feature"> {
  idempotencyKey?: string;
  metadata?: CreditMetadata | null;
}

export interface PreviewOperation {
  operation: string;
  estimate: Decimal | null;
  feature: string | null;
  measures: Record<string, string | number | boolean | Decimal.Value>;
}

export interface PreviewOperationResult {
  requestIndex: number;
  errorCode: string | null;
  spendable: Decimal;
}

/**
 * Abstract base for credit storage backends.
 *
 * Split into two tiers:
 *  - **Core** (abstract, must be implemented): balance/credit ops, the atomic
 *    lease lifecycle, bursar-config versioning, plan management,
 *    refunds, and expiry sweeping. Every backend needs these.
 *  - **Optional capabilities** (concrete, default-throwing): usage analytics,
 *    and ledger listing. A custom store that
 *    doesn't need these can skip them entirely — the default implementation
 *    throws {@link CapabilityNotSupportedError} instead of forcing a stub.
 */
export abstract class CreditStore {
  async reverseUsageCharge(
    _userId: string,
    _chargeId: string,
    _options: ReverseUsageChargeOptions,
  ): Promise<UsageChargeReversal> {
    throw new CapabilityNotSupportedError("reverseUsageCharge is not supported by this store");
  }
  async getOperationReceipt(
    _userId: string,
    _key: string,
    _kind: "charge" | "lease",
  ): Promise<OperationReceipt | null> {
    throw new CapabilityNotSupportedError("getOperationReceipt is not supported by this store");
  }
  /** Tenant bound to this store, when the backend partitions data by tenant. */
  readonly tenantId?: string;
  /** Optional provider namespace exposed by environment-aware stores. */
  readonly providerEnvironment?: ProviderEnvironment;

  abstract getBalance(userId: string): Promise<BalanceResult>;
  abstract addCredits(
    userId: string,
    amount: Decimal,
    options: AddCreditsOptions,
  ): Promise<AddCreditsResult>;
  /**
   * Atomically calculate-and-charge in one server-side transaction:
   * consume free allowance, enforce plan policy and quotas, and debit the net
   * amount, idempotency-keyed end-to-end.
   */
  abstract deductWithAllowance(
    userId: string,
    amount: Decimal,
    options: DeductWithAllowanceOptions,
  ): Promise<DeductionResult>;

  // ── Lease lifecycle (atomic admission) ─────────────────────────────
  //
  // The lease is the canonical admission primitive.
  // ``reserve``/``settle``/``release`` on the manager map onto these.
  // ``available = balance − Σ(amount WHERE status='active' AND unexpired)``.

  /**
   * Atomically acquire a lease (hold) — the only authoritative admission control.
   *
   * The store atomically applies the plan's concurrency, entitlement, quota,
   * allowance and credit-line rules. Business failures are returned via
   * ``LeaseResult.error``; the store never raises domain exceptions.
   */
  abstract createLease(
    userId: string,
    amount: Decimal | null,
    operationType: string,
    options: CreateLeaseOptions,
  ): Promise<LeaseResult>;

  /**
   * Charge the actual cost against a lease, then mark it settled.
   *
   * Charges the full actual amount, even above the hold. A null amount charges
   * the held amount. Business failures are returned via ``DeductionResult.error``;
   * a replay returns the original result idempotently.
   */
  abstract settleLease(
    userId: string,
    leaseId: string,
    amount: Decimal | null,
    options?: SettleLeaseOptions,
  ): Promise<DeductionResult>;

  async previewOperations(
    _userId: string,
    _requests: readonly PreviewOperation[],
    _expectedPlanId: string | null,
    _expectedRevisionNo: number | null,
  ): Promise<PreviewOperationResult[]> {
    throw new CapabilityNotSupportedError("previewOperations is not supported by this store");
  }

  /** Read the immutable catalog and rate card captured at lease admission. */
  abstract getLeasePricingContext(
    userId: string,
    leaseId: string,
  ): Promise<LeasePricingContext | null>;

  /**
   * Release a lease without charging; safe to repeat after failed or aborted work.
   *
   * Transitions an ``active``/``expired`` lease to ``released`` and reports
   * ``released=true``; otherwise reports ``released=false`` with a ``reason``.
   */
  abstract releaseLease(userId: string, leaseId: string): Promise<ReleaseResult>;

  /**
   * Extend an active lease for a long-running job.
   *
   * Returns ``error="expired_lease"`` if the TTL already elapsed and
   * ``error="missing_lease"`` if missing/other-user/finalized.
   */
  abstract renewLease(userId: string, leaseId: string, ttlSeconds: number): Promise<LeaseResult>;

  /**
   * Advisory, non-locking read of ``available = balance − Σ active holds``.
   *
   * For UI only — never an admission gate; may be stale the instant it is read.
   */

  abstract getAvailable(userId: string): Promise<AvailableResult>;

  abstract getActiveCatalog(): Promise<CatalogRevision | null>;
  abstract publishAndActivateCatalog(
    config: BursarConfigData | JsonObject,
    label?: string | null,
    rollout?: Record<string, PlanRolloutStrategy> | null,
  ): Promise<string>;
  abstract publishCatalogDraft(
    config: BursarConfigData | JsonObject,
    label?: string | null,
  ): Promise<string>;

  // Catalog revision history and activation.
  abstract getCatalogHistory(): Promise<CatalogRevisionSummary[]>;
  abstract getCatalogRevision(version: number): Promise<CatalogRevision | null>;
  abstract activateCatalogRevision(
    version: number,
    rollout?: Record<string, PlanRolloutStrategy> | null,
  ): Promise<string>;

  abstract getUserPlan(userId: string): Promise<GetUserPlanResult>;
  abstract previewCatalogRollout(
    config: BursarConfigData,
    rollout?: Record<string, PlanRolloutStrategy> | null,
  ): Promise<CatalogRolloutPreview[]>;
  abstract setUserPlan(
    userId: string,
    planKey: string,
    planAssignedAt?: Date | null,
  ): Promise<SetUserPlanResult>;
  abstract unsetUserPlan(userId: string): Promise<UnsetUserPlanResult>;
  abstract setPlanRevisionPin(userId: string, pinned: boolean): Promise<boolean>;
  abstract movePlanAccounts(
    fromPlan: string,
    toPlan: string,
    options?: { limit?: number },
  ): Promise<number>;
  abstract checkFeature(userId: string, feature: string): Promise<CheckFeatureResult>;
  abstract getQuotaState(userId: string, quotaKey?: string | null): Promise<QuotaState[]>;
  abstract listQuotaEvents(userId: string, options?: ListQuotaEventsOptions): Promise<QuotaEvent[]>;
  abstract checkAllowance(userId: string): Promise<AllowanceResult | null>;

  abstract revokeCreditsByEntryType(
    userId: string,
    entryType: string,
  ): Promise<RevokeCreditsResult>;

  // ── Refunds ────────────────────────────────────────────────────────
  abstract refundCredits(entryId: string, options: RefundCreditsOptions): Promise<RefundResult>;

  // ── Credit expiry ────────────────────────────────────────────────────
  /**
   * Sweep expired credit grants and debit the aggregate/tier balances.
   *
   * When `userId` is omitted (default), sweeps globally across every user —
   * unchanged behaviour/output shape from before this parameter existed. When
   * given, restricts the scan/expiry to that user's transactions only (used by
   * bounded expiry sweep operation).
   */
  abstract sweepExpiredCredits(
    dryRun?: boolean,
    userId?: string,
    limit?: number,
  ): Promise<SweepResult>;

  // ── Credit buckets ─────────────────────────────────────────────────────
  /**
   * Per-bucket credit balances for a user (credit buckets).
   *
   * Sorted by `priority` ascending. When no buckets are configured, synthesizes
   * a single `"default"` entry from the aggregate balance so the shape is
   * uniform either way.
   */
  abstract getBucketBalances(userId: string): Promise<BucketBalancesResult>;

  /** Assign an unassigned account and apply signup grants in one transaction. */
  async provisionAccount(_request: AccountCreatedInput): Promise<AccountCreatedResult> {
    throw new CapabilityNotSupportedError("provisionAccount is not supported by this store");
  }

  /** Execute one configured grant-program event. */
  async executeGrantProgram(
    _request: ExecuteGrantProgramRequest,
  ): Promise<GrantProgramAwardResult[]> {
    throw new CapabilityNotSupportedError("executeGrantProgram is not supported by this store");
  }

  // ── Usage analytics (optional capability) ────────────────────────────
  async spendByUser(_start: Date, _end: Date): Promise<SpendByUserRow[]> {
    throw new CapabilityNotSupportedError("spendByUser is not supported by this store");
  }
  async spendByModel(_start: Date, _end: Date): Promise<SpendByModelRow[]> {
    throw new CapabilityNotSupportedError("spendByModel is not supported by this store");
  }
  async topUsers(_limit: number, _start: Date, _end: Date): Promise<TopUserRow[]> {
    throw new CapabilityNotSupportedError("topUsers is not supported by this store");
  }
  async dailySpend(_start: Date, _end: Date): Promise<DailySpendRow[]> {
    throw new CapabilityNotSupportedError("dailySpend is not supported by this store");
  }
  async aggregateStats(_start: Date, _end: Date): Promise<AggregateStats> {
    throw new CapabilityNotSupportedError("aggregateStats is not supported by this store");
  }

  // ── Transaction listing (optional capability) ────────────────────────
  async listLedgerEntries(
    _userId: string,
    _options?: ListLedgerEntriesOptions,
  ): Promise<LedgerPage> {
    throw new CapabilityNotSupportedError("listLedgerEntries is not supported by this store");
  }
  abstract listUsageEntries(userId: string, options?: ListUsageEntriesOptions): Promise<LedgerPage>;

  /** Read metered usage charges, including allowance-covered events. */
  async listUsageCharges(
    _userId: string,
    _options?: ListUsageChargesOptions,
  ): Promise<UsageChargePage> {
    throw new CapabilityNotSupportedError("listUsageCharges is not supported by this store");
  }

  /** Append priced usage telemetry without debiting the account again. */
  async recordUsage(
    _userId: string,
    _operation: string,
    _requested: Decimal,
    _options: DeductWithAllowanceOptions,
  ): Promise<UsageRecordResult> {
    throw new CapabilityNotSupportedError("recordUsage is not supported by this store");
  }

  // ── Single transaction lookup (optional capability) ──────────────────
  /**
   * Fetch a single transaction by ID. Returns `null` when the transaction
   * does not exist or belongs to a different user.
   */
  async getLedgerEntry(_userId: string, _entryId: string): Promise<LedgerEntry | null> {
    throw new CapabilityNotSupportedError("getLedgerEntry is not supported by this store");
  }
}

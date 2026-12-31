/** Confirmed plan changes can be retried using the same operation key and request. */
export const PLAN_CHANGE_REPLAY_SAFE = true;

export { PricingEngine } from "./engine.js";
export type { CostBreakdown } from "./breakdown.js";
export type { UsageMetrics } from "./metrics.js";
export type {
  BursarConfigData,
  CatalogRollout,
  ParsedBursarConfig,
  PricingConfig,
  CreditsConfig,
  PlanDefinition,
  PlanEvolution,
  PlanRollout,
  PlanRolloutStrategy,
  CommerceConfig,
  Window,
  Charge,
  FeatureDefinition,
} from "./config.js";
export {
  canonicalBursarConfigDict,
  canonicalCatalogRolloutDict,
  loadCatalogRollout,
  loadConfigFromDict,
  validateCatalogRollout,
} from "./config.js";
export { projectPublicCatalog } from "./catalog.js";
export type {
  PublicCatalog,
  PublicCatalogOffer,
  PublicCatalogScope,
  PublicCatalogPlan,
  PublicCatalogWindow,
} from "./catalog.js";
export {
  AutoRechargeDisabledError,
  AutoRechargeNotConfiguredError,
  BillingError,
  BursarError,
  CapabilityNotConfiguredError,
  CapabilityNotSupportedError,
  CapReachedError,
  ConcurrencyLimitError,
  CreditError,
  ConfigError,
  ExpressionError,
  FeatureNotEntitledError,
  ImportError,
  IdempotencyConflictError,
  InsufficientCreditsError,
  LeaseExpiredError,
  LeaseNotFoundError,
  OperationNotAllowedError,
  OperationCancelledError,
  PaymentMethodRequiredError,
  ProviderCapabilityNotSupportedError,
  ProviderResponseError,
  CatalogNotLoadedError,
  StaleQuoteError,
  RefundError,
  QuotaExceededError,
  StoreError,
  StoreClosedError,
  StoreTimeoutError,
  StoreUnavailableError,
  bursarErrorHttpStatus,
  bursarErrorPublicMessage,
  isBursarError,
  isRetryableBursarError,
} from "./errors.js";
export type {
  BursarErrorCategory,
  BursarErrorDetails,
  BursarErrorOptions,
  SerializedBursarError,
  StoreErrorOptions,
} from "./errors.js";
export {
  chargeFixedJob,
  admitFixedJob,
  findFixedJobCharge,
  refundFixedJob,
  isDefiniteFixedJobDenial,
} from "./credits/fixed-job.js";
export type { FixedJobCharge, FixedJobCredits } from "./credits/fixed-job.js";
export { retryBursarOperation } from "./retry.js";
export type { BursarRetryOptions } from "./retry.js";
export { validateExpression, evaluateExpression } from "./expr.js";
export {
  BURSAR_INSTRUMENTATION_SCOPE,
  BURSAR_INSTRUMENTATION_VERSION,
  NOOP_INSTRUMENTATION,
  NoopInstrumentation,
  getDefaultInstrumentation,
  sanitizeTelemetryAttributes,
  setDefaultInstrumentation,
  telemetryErrorAttributes,
  telemetryOperationAttributes,
} from "./telemetry/index.js";
export type {
  Instrumentation,
  TelemetryAttributes,
  TelemetryAttributeValue,
} from "./telemetry/index.js";

// Application facade. Credit/billing orchestration is internal to Bursar.
export { AccountService, Bursar, CatalogService } from "./bursar.js";
export type {
  BillingBursarOptions,
  BillingServiceOptions,
  BursarOptions,
  BillingCapability,
  BillingEventSink,
  CommerceOptions,
  CreditsService,
  CreditsOnlyBursarOptions,
} from "./bursar.js";
export * from "./commerce/index.js";

// Credit domain models and facade method inputs.
export type * from "./credits/types/index.js";
export type * from "./credits/service-types.js";

// Store options
export type {
  CreateLeaseOptions,
  CreateTeamOptions,
  DeductTeamStoreOptions,
  OperationUsageOptions,
  SettleLeaseOptions,
} from "./credits/store.js";
// Stores
export { CreditStore } from "./credits/store.js";
export { PostgresStore } from "./credits/postgres/store.js";
export type { PostgresStoreOptions } from "./credits/postgres/store.js";
export type { PostgresConnectionOptions } from "./shared/postgres-client.js";
export { resolveProviderId } from "./config/parse-commerce.js";
export { PROVIDER_ENVIRONMENTS } from "./providers/environment.js";
export type { ProviderEnvironment } from "./providers/environment.js";

// Events
export type { CreditEvent, CreditEventType } from "./credits/events.js";
export { CreditEventEmitter } from "./credits/events.js";

// Billing
export {
  BillingStore,
  PostgresBillingStore,
  AUTO_RECHARGE_STATES,
  BillingEventType,
} from "./billing/index.js";
export type * from "./billing/types/index.js";
export type {
  AutoRechargeAttemptClaim,
  AutoRechargeAttemptUpdate,
  AutoRechargeProviderPaymentUpdate,
  AutoRechargeOutcome,
  AutoRechargeProcessResult,
  BillingCreditGrantCreate,
  BillingDisputeUpsert,
  BillingInvoiceUpsert,
  BillingPaymentUpsert,
  BillingRefundUpsert,
  BillingSubscriptionChangeUpdate,
  BillingSubscriptionConflictCreate,
  CheckoutIntentCreate,
  CheckoutIntentUpdate,
  PostgresBillingStoreOptions,
} from "./billing/index.js";
export type { BillingRefundAction } from "./billing/billing-store.js";

export {
  previewMeteredEntitlements,
  fixedJobEntitlement,
  capacityEntitlement,
  meteredEntitlementReasonAt,
} from "./credits/metered-entitlements.js";
export type {
  MeteredEntitlement,
  MeteredEntitlementDescriptor,
  MeteredEntitlementsResult,
} from "./credits/metered-entitlements.js";

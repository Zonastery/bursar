import { StoreError } from "../errors.js";
import type { BillingStore } from "./billing-store.js";
import type {
  BillingAutoRechargeAttempt,
  BillingAutoRechargeProfile,
  BillingCustomerRecord,
  BillingEvent,
  BillingEventResult,
  BillingOfferResult,
  BillingPreferences,
  BillingSubscriptionChange,
  BillingSubscriptionChangeInput,
  BillingSubscriptionState,
  BillingSubscriptionStatus,
  BillingTopupResult,
  CheckoutIntent,
  ListBillingInvoicesOptions,
} from "./types/index.js";
import { SUBSCRIPTION_STATUS } from "./types/index.js";
import { AutoRechargeService } from "./auto-recharge-service.js";
import { BillingEventProcessor } from "./event-processor.js";
import type {
  AutoRechargeAttemptClaim,
  AutoRechargeAttemptUpdate,
  AutoRechargeProviderPaymentUpdate,
  BillingSubscriptionChangeUpdate,
  BillingSubscriptionConflictCreate,
  CheckoutIntentCreate,
  CheckoutIntentUpdate,
} from "./contracts.js";
import type { BillingServiceOptions } from "./service-types.js";
import type { JsonObject } from "../shared/json.js";
export type { BillingProvisioningPort, BillingServiceOptions } from "./service-types.js";

const CANCELLABLE_STATUSES = new Set<BillingSubscriptionStatus>([
  SUBSCRIPTION_STATUS.ACTIVE,
  SUBSCRIPTION_STATUS.TRIALING,
  SUBSCRIPTION_STATUS.PAST_DUE,
  SUBSCRIPTION_STATUS.INCOMPLETE,
  SUBSCRIPTION_STATUS.UNPAID,
  SUBSCRIPTION_STATUS.PAUSED,
]);

/** Tenant-scoped billing lifecycle and provider-independent billing operations. */
export class BillingService {
  readonly autoRecharge: AutoRechargeService;
  private readonly events: BillingEventProcessor;

  get hasProvisioning(): boolean {
    return this.events.hasProvisioning;
  }

  constructor(
    private readonly store: BillingStore,
    options?: BillingServiceOptions,
  ) {
    this.events = new BillingEventProcessor(store, options);
    this.autoRecharge = new AutoRechargeService(store);
  }

  createOrGetCheckoutIntent(input: CheckoutIntentCreate): Promise<CheckoutIntent> {
    return this.store.createOrGetCheckoutIntent(input);
  }

  claimCheckoutDispatch(id: string): Promise<boolean> {
    if (!this.store.claimCheckoutDispatch || !this.store.checkoutSessionMatches) {
      throw new StoreError(
        "Paddle requires a billing store with checkout dispatch and session verification",
      );
    }
    return this.store.claimCheckoutDispatch(id);
  }

  updateCheckoutIntent(id: string, update: CheckoutIntentUpdate): Promise<void> {
    return this.store.updateCheckoutIntent(id, update);
  }

  findCheckoutIntent(subjectId: string, operationKey: string, provider?: string) {
    return this.store.findCheckoutIntent(subjectId, operationKey, provider);
  }

  getCheckoutIntent(id: string, subjectId: string): Promise<CheckoutIntent | null> {
    return this.store.getCheckoutIntent(id, subjectId);
  }

  getActiveSubscription(userId: string): Promise<BillingSubscriptionState | null> {
    return this.store.getUserSubscription(userId, [
      SUBSCRIPTION_STATUS.ACTIVE,
      SUBSCRIPTION_STATUS.TRIALING,
    ]);
  }

  getUserPreferences(userId: string): Promise<BillingPreferences | null> {
    return this.store.getBillingPreferences(userId);
  }

  listBillingInvoices(userId: string, options?: ListBillingInvoicesOptions) {
    return this.store.listBillingInvoices(userId, options);
  }

  hasBillingInvoice(userId: string, provider: string, providerInvoiceId: string) {
    return this.store.hasBillingInvoice(userId, provider, providerInvoiceId);
  }

  async getOwnedBillingPaymentDocument(
    userId: string,
    provider: string,
    providerPaymentId: string,
    providerDocumentId: string,
    options?: { requireInvoiceLink?: boolean },
  ): Promise<{
    providerPaymentId: string;
    providerInvoiceId: string | null;
  } | null> {
    const payment = await this.store.getBillingPayment(provider, providerPaymentId);
    if (
      payment !== null &&
      payment.userId === userId &&
      payment.provider === provider &&
      payment.providerPaymentId === providerPaymentId &&
      (payment.providerInvoiceId === providerDocumentId ||
        (!options?.requireInvoiceLink && payment.providerPaymentId === providerDocumentId))
    ) {
      return {
        providerPaymentId: payment.providerPaymentId,
        providerInvoiceId: payment.providerInvoiceId,
      };
    }
    return null;
  }

  upsertBillingSubscription(state: BillingSubscriptionState): Promise<void> {
    return this.store.upsertBillingSubscription(state);
  }

  createBillingSubscriptionChange(
    input: BillingSubscriptionChangeInput,
  ): Promise<BillingSubscriptionChange> {
    return this.store.createBillingSubscriptionChange(input);
  }

  findBillingSubscriptionChange(
    provider: string,
    subscriptionId: string,
    operationKey: string,
  ): Promise<BillingSubscriptionChange | null> {
    return this.store.findBillingSubscriptionChange(provider, subscriptionId, operationKey);
  }

  getOpenBillingSubscriptionChange(
    provider: string,
    providerSubscriptionId: string,
  ): Promise<BillingSubscriptionChange | null> {
    return this.store.getOpenBillingSubscriptionChange(provider, providerSubscriptionId);
  }

  updateBillingSubscriptionChange(
    id: string,
    update: BillingSubscriptionChangeUpdate,
  ): Promise<void> {
    return this.store.updateBillingSubscriptionChange(id, update);
  }

  recordSubscriptionConflict(input: BillingSubscriptionConflictCreate): Promise<void> {
    return this.store.recordSubscriptionConflict(input);
  }

  updateUserPreferences(preferences: BillingPreferences): Promise<void> {
    return this.store.upsertBillingPreferences(preferences);
  }

  getAutoRechargeProfile(userId: string): Promise<BillingAutoRechargeProfile | null> {
    return this.store.getAutoRechargeProfile(userId);
  }

  getActiveCatalogRevision(): Promise<{
    id: string;
    config: JsonObject;
  } | null> {
    return this.store.getActiveCatalogRevision();
  }

  getActiveCatalogDocument(): Promise<JsonObject | null> {
    return this.store.getActiveCatalogDocument();
  }

  async listCancellableProviderSubscriptionIds(userId: string): Promise<string[]> {
    const subscriptions = await this.listCancellableSubscriptions(userId);
    return subscriptions.map((subscription) => subscription.providerSubscriptionId);
  }

  async listCancellableSubscriptions(userId: string): Promise<BillingSubscriptionState[]> {
    const subscriptions = await this.store.getUserSubscriptions(userId);
    return subscriptions.filter(
      (subscription) =>
        subscription.status != null &&
        CANCELLABLE_STATUSES.has(subscription.status) &&
        Boolean(subscription.providerSubscriptionId),
    );
  }

  async pseudonymizeFinancialSubject(userId: string): Promise<void> {
    await this.store.pseudonymizeFinancialSubject(userId);
  }

  upsertAutoRechargeProfile(profile: BillingAutoRechargeProfile): Promise<void> {
    return this.store.upsertAutoRechargeProfile(profile);
  }

  claimAutoRechargeAttempt(
    input: AutoRechargeAttemptClaim,
  ): Promise<BillingAutoRechargeAttempt | null> {
    return this.store.claimAutoRechargeAttempt(input);
  }

  /**
   * Advance a recharge attempt. To reconcile an unknown provider outcome,
   * first independently verify the provider payment and its attempt, subject,
   * amount and currency; bind its ID with state `processing`, then replay the
   * verified payment webhook. Never infer the payment solely from metadata.
   */
  updateAutoRechargeAttempt(input: AutoRechargeAttemptUpdate): Promise<void> {
    return this.store.updateAutoRechargeAttempt(input);
  }

  updateAutoRechargeAttemptByProviderPayment(
    input: AutoRechargeProviderPaymentUpdate,
  ): Promise<boolean> {
    return this.store.updateAutoRechargeAttemptByProviderPayment(input);
  }

  countAutoRechargeAttempts(userId: string, since: string | Date): Promise<number> {
    return this.store.countAutoRechargeAttempts(userId, since);
  }

  getCustomerByUserId(
    userId: string,
    provider?: string | null,
  ): Promise<BillingCustomerRecord | null> {
    return this.store.getBillingCustomerByUserId(userId, provider);
  }

  resolveOffer(
    provider: string,
    productId?: string | null,
    priceId?: string | null,
  ): Promise<BillingOfferResult | null> {
    return this.store.resolveBillingOffer(provider, productId, priceId);
  }

  resolveOfferByLookup(provider: string, lookupKey: string): Promise<BillingOfferResult | null> {
    return this.store.resolveBillingOfferByLookup(provider, lookupKey);
  }

  resolveTopup(
    provider: string,
    productId?: string | null,
    priceId?: string | null,
  ): Promise<BillingTopupResult | null> {
    return this.store.resolveCreditTopup(provider, productId, priceId);
  }

  resolveTopupByLookup(provider: string, lookupKey: string): Promise<BillingTopupResult | null> {
    return this.store.resolveCreditTopupByLookup(provider, lookupKey);
  }

  upsertCustomer(
    provider: string,
    providerCustomerId: string,
    userId: string,
    email?: string | null,
  ): Promise<void> {
    return this.store.upsertBillingCustomer(provider, providerCustomerId, userId, email);
  }

  async getUserSubscription(userId: string): Promise<BillingSubscriptionState | null> {
    // Keep an older active subscription visible when a historical provider
    // reports its cancellation later. Only fall back to canceled history when
    // no current subscription exists.
    const subscription = await this.store.getUserSubscription(userId, [
      SUBSCRIPTION_STATUS.ACTIVE,
      SUBSCRIPTION_STATUS.TRIALING,
      SUBSCRIPTION_STATUS.PAST_DUE,
      SUBSCRIPTION_STATUS.INCOMPLETE,
      SUBSCRIPTION_STATUS.CANCELED,
    ]);
    return this.expireGraceIfNeeded(subscription);
  }

  async getBlockingSubscription(userId: string): Promise<BillingSubscriptionState | null> {
    const subscription = await this.store.getUserSubscription(userId, [
      SUBSCRIPTION_STATUS.ACTIVE,
      SUBSCRIPTION_STATUS.TRIALING,
      SUBSCRIPTION_STATUS.PAST_DUE,
      SUBSCRIPTION_STATUS.INCOMPLETE,
    ]);
    return this.expireGraceIfNeeded(subscription);
  }

  async expirePastDueGracePeriods(now = new Date()): Promise<number> {
    if (!this.events.hasProvisioning) return 0;
    const asOf = now.toISOString();
    const candidates = await this.store.listExpiredGraceSubscriptions(asOf);
    let expiredCount = 0;
    for (const candidate of candidates) {
      if (!candidate.subscriptionId || !candidate.graceEndsAt) continue;
      if (
        await this.store.expireSubscriptionGracePeriod(
          candidate.userId,
          candidate.subscriptionId,
          candidate.graceEndsAt,
          asOf,
        )
      ) {
        expiredCount += 1;
      }
    }
    return expiredCount;
  }

  private async expireGraceIfNeeded(
    subscription: BillingSubscriptionState | null,
  ): Promise<BillingSubscriptionState | null> {
    if (
      !subscription ||
      !this.events.hasProvisioning ||
      subscription.status !== "past_due" ||
      subscription.graceExpiredAt ||
      !subscription.graceEndsAt ||
      new Date(subscription.graceEndsAt).getTime() > Date.now() ||
      !subscription.subscriptionId
    ) {
      return subscription;
    }

    const expiredAt = new Date().toISOString();
    const marked = await this.store.expireSubscriptionGracePeriod(
      subscription.userId,
      subscription.subscriptionId,
      subscription.graceEndsAt,
      expiredAt,
    );
    return marked ? { ...subscription, graceExpiredAt: expiredAt } : subscription;
  }

  /** Invalidate cached provider offer resolution. */
  invalidateOfferCache(): void {
    this.events.invalidateOfferCache();
  }

  ingestBillingEvent(event: BillingEvent): Promise<BillingEventResult> {
    return this.events.ingestBillingEvent(event);
  }
}

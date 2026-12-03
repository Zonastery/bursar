import type { BillingStore } from "./billing-store.js";
import type {
  BillingAutoRechargeAttempt,
  BillingAutoRechargeAttemptState,
  BillingAutoRechargeProfile,
  BillingCustomerRecord,
  BillingEvent,
  BillingEventResult,
  BillingOfferResult,
  BillingPreferences,
  BillingSubscriptionChange,
  BillingSubscriptionChangeInput,
  BillingSubscriptionState,
  BillingTopupResult,
  CheckoutIntent,
  ListBillingInvoicesOptions,
} from "./types/index.js";
import { SUBSCRIPTION_STATUS } from "./types/index.js";
import { AutoRechargeService } from "./auto-recharge-service.js";
import { BillingEventProcessor } from "./event-processor.js";
import { BillingManagement } from "./management.js";
import type { BillingServiceOptions } from "./service-types.js";
import type { JsonObject } from "../shared/json.js";
export type { BillingProvisioningPort, BillingServiceOptions } from "./service-types.js";

/**
 * Provider-agnostic billing lifecycle state machine.
 * Mirrors the Python billing service implementation.
 */
export class BillingService {
  readonly autoRecharge: AutoRechargeService;
  private readonly store: BillingStore;

  get providerEnvironment() {
    return this.store.providerEnvironment;
  }
  private readonly management: BillingManagement;
  private readonly events: BillingEventProcessor;

  get hasProvisioning(): boolean {
    return this.events.hasProvisioning;
  }

  constructor(store: BillingStore, options?: BillingServiceOptions) {
    this.store = store;
    this.management = new BillingManagement(store);
    this.events = new BillingEventProcessor(store, options);
    this.autoRecharge = new AutoRechargeService(this);
  }

  async createOrGetCheckoutIntent(
    input: Parameters<BillingStore["createOrGetCheckoutIntent"]>[0],
  ): Promise<CheckoutIntent> {
    return this.management.createOrGetCheckoutIntent(input);
  }

  async updateCheckoutIntent(
    id: string,
    update: Parameters<BillingStore["updateCheckoutIntent"]>[1],
  ): Promise<void> {
    await this.management.updateCheckoutIntent(id, update);
  }

  async findCheckoutIntent(subjectId: string, operationKey: string, provider?: string) {
    return this.store.findCheckoutIntent(subjectId, operationKey, provider);
  }

  async getCheckoutIntent(id: string, subjectId: string): Promise<CheckoutIntent | null> {
    return this.management.getCheckoutIntent(id, subjectId);
  }

  async getActiveSubscription(userId: string): Promise<BillingSubscriptionState | null> {
    return this.management.getActiveSubscription(userId);
  }

  async getUserPreferences(userId: string): Promise<BillingPreferences | null> {
    return this.management.getUserPreferences(userId);
  }

  async listBillingInvoices(userId: string, options?: ListBillingInvoicesOptions) {
    return this.management.listBillingInvoices(userId, options);
  }

  async hasBillingInvoice(userId: string, provider: string, providerInvoiceId: string) {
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

  async upsertBillingSubscription(state: BillingSubscriptionState): Promise<void> {
    await this.management.upsertBillingSubscription(state);
  }

  async createBillingSubscriptionChange(
    input: BillingSubscriptionChangeInput,
  ): Promise<BillingSubscriptionChange> {
    return this.management.createBillingSubscriptionChange(input);
  }

  async findBillingSubscriptionChange(
    provider: string,
    subscriptionId: string,
    operationKey: string,
  ): Promise<BillingSubscriptionChange | null> {
    return this.management.findBillingSubscriptionChange(provider, subscriptionId, operationKey);
  }

  async getOpenBillingSubscriptionChange(
    provider: string,
    providerSubscriptionId: string,
  ): Promise<BillingSubscriptionChange | null> {
    return this.management.getOpenBillingSubscriptionChange(provider, providerSubscriptionId);
  }

  async updateBillingSubscriptionChange(
    id: string,
    update: Parameters<BillingStore["updateBillingSubscriptionChange"]>[1],
  ): Promise<void> {
    await this.management.updateBillingSubscriptionChange(id, update);
  }

  async recordSubscriptionConflict(
    input: Parameters<BillingStore["recordSubscriptionConflict"]>[0],
  ): Promise<void> {
    await this.management.recordSubscriptionConflict(input);
  }

  async updateUserPreferences(preferences: BillingPreferences): Promise<void> {
    await this.management.updateUserPreferences(preferences);
  }

  async getAutoRechargeProfile(userId: string): Promise<BillingAutoRechargeProfile | null> {
    return this.management.getAutoRechargeProfile(userId);
  }

  async getActiveCatalogRevision(): Promise<{
    id: string;
    config: JsonObject;
  } | null> {
    return this.store.getActiveCatalogRevision();
  }

  async getActiveCatalogDocument(): Promise<JsonObject | null> {
    return this.management.getActiveCatalogDocument();
  }

  async listCancellableProviderSubscriptionIds(userId: string): Promise<string[]> {
    return this.management.listCancellableProviderSubscriptionIds(userId);
  }

  async listCancellableSubscriptions(userId: string): Promise<BillingSubscriptionState[]> {
    return this.management.listCancellableSubscriptions(userId);
  }

  async pseudonymizeFinancialSubject(userId: string): Promise<void> {
    await this.management.pseudonymizeFinancialSubject(userId);
  }

  async upsertAutoRechargeProfile(
    profile: BillingAutoRechargeProfile,
    options?: { resetCooldown?: boolean },
  ): Promise<void> {
    await this.management.upsertAutoRechargeProfile(profile, options);
  }

  async resumeAutoRechargeProfile(profile: BillingAutoRechargeProfile): Promise<boolean> {
    return this.management.resumeAutoRechargeProfile(profile);
  }

  async claimAutoRechargeAttempt(input: {
    userId: string;
    idempotencyKey: string;
    expectedProductId: string;
    expectedQuantity: number;
    expectedTopupKey: string;
  }): Promise<BillingAutoRechargeAttempt | null> {
    return this.management.claimAutoRechargeAttempt(input);
  }

  /**
   * Advance a recharge attempt. To reconcile an unknown provider outcome,
   * first independently verify the provider payment and its attempt, subject,
   * amount and currency; bind its ID with state `processing`, then replay the
   * verified payment webhook. Never infer the payment solely from metadata.
   */
  async updateAutoRechargeAttempt(input: {
    id: string;
    state: BillingAutoRechargeAttemptState;
    providerAttemptId?: string | null;
    failureCode?: string | null;
    failureMessage?: string | null;
    metadata?: JsonObject;
  }): Promise<void> {
    await this.management.updateAutoRechargeAttempt(input);
  }

  async updateAutoRechargeAttemptByProviderPayment(input: {
    provider: string;
    providerPaymentId: string;
    expectedAttemptId?: string;
    expectedUserId?: string;
    state: BillingAutoRechargeAttemptState;
    failureCode?: string | null;
    failureMessage?: string | null;
  }): Promise<boolean> {
    return this.management.updateAutoRechargeAttemptByProviderPayment(input);
  }

  async getAutoRechargeOperationalWindow(userId: string): Promise<{
    maxRecharges: number;
    windowStart: string;
    windowEnd: string;
    count: number;
  } | null> {
    return this.management.getAutoRechargeOperationalWindow(userId);
  }

  async countAutoRechargeAttempts(userId: string, since: string | Date): Promise<number> {
    return this.management.countAutoRechargeAttempts(userId, since);
  }

  async getCustomerByUserId(
    userId: string,
    provider?: string | null,
  ): Promise<BillingCustomerRecord | null> {
    return this.management.getCustomerByUserId(userId, provider);
  }

  async resolveOffer(
    provider: string,
    productId?: string | null,
    priceId?: string | null,
  ): Promise<BillingOfferResult | null> {
    return this.management.resolveOffer(provider, productId, priceId);
  }

  async resolveOfferByLookup(
    provider: string,
    lookupKey: string,
  ): Promise<BillingOfferResult | null> {
    return this.management.resolveOfferByLookup(provider, lookupKey);
  }

  async resolveTopup(
    provider: string,
    productId?: string | null,
    priceId?: string | null,
  ): Promise<BillingTopupResult | null> {
    return this.management.resolveTopup(provider, productId, priceId);
  }

  async resolveTopupByLookup(
    provider: string,
    lookupKey: string,
  ): Promise<BillingTopupResult | null> {
    return this.management.resolveTopupByLookup(provider, lookupKey);
  }

  async upsertCustomer(
    provider: string,
    providerCustomerId: string,
    userId: string,
    email?: string | null,
  ): Promise<void> {
    await this.management.upsertCustomer(provider, providerCustomerId, userId, email);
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

  async ingestBillingEvent(event: BillingEvent): Promise<BillingEventResult> {
    return this.events.ingestBillingEvent(event);
  }
}

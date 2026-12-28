import { loadConfigFromDict } from "../config.js";
import { LRUCache } from "lru-cache";
import { z } from "zod";
import type { NormalizedLogger } from "../shared/logger.js";
import { normalizeLogger } from "../shared/logger.js";
import type { BillingStore } from "./billing-store.js";
import type {
  BillingEvent,
  BillingEventResult,
  BillingOfferResult,
  BillingSubscriptionState,
  BillingSubscriptionStatus,
  SubscriptionEntitlementOutcome,
} from "./types/index.js";
import { BillingEventType } from "./types/index.js";
import { BillingFinancialEventHandlers } from "./financial-event-handlers.js";
import { StoreError } from "../errors.js";
import type { BillingProvisioningPort, BillingServiceOptions } from "./service-types.js";
import type { JsonObject } from "../shared/json.js";

interface OfferCacheValue {
  offer: BillingOfferResult | null;
}

interface OfferContext {
  provider: string;
  productId: string | null;
  priceId: string | null;
}

interface SubscriptionEventOptions {
  action: string;
  status?: BillingSubscriptionStatus | null;
  cancelAtPeriodEnd?: boolean | null;
  resolveOffers?: boolean;
  graceEndsAt?: string | null;
  graceExpiredAt?: string | null;
}

interface SubscriptionStateOverrides {
  status?: BillingSubscriptionStatus | null;
  cancelAtPeriodEnd?: boolean | null;
  offerKey?: string | null;
  offerId?: string | null;
  plan?: string | null;
  interval?: string | null;
  intervalCount?: number | null;
  metadata?: JsonObject | null;
  graceEndsAt?: string | null;
  graceExpiredAt?: string | null;
}

export class BillingEventHandlers {
  private readonly provisioning: BillingProvisioningPort | null;
  private readonly autoSelectEntitlementSource: boolean;
  private readonly pastDueGracePeriodMs: number;
  private readonly logger: NormalizedLogger;
  private readonly offerCache: LRUCache<string, OfferCacheValue, OfferContext>;
  private readonly financial: BillingFinancialEventHandlers;
  private readonly handlerMap: Record<string, (event: BillingEvent) => Promise<BillingEventResult>>;

  get hasProvisioning(): boolean {
    return this.provisioning !== null;
  }

  constructor(
    private readonly store: BillingStore,
    options?: BillingServiceOptions,
  ) {
    this.provisioning = options?.provisioning ?? null;
    this.autoSelectEntitlementSource = options?.autoSelectEntitlementSource ?? true;
    this.pastDueGracePeriodMs = options?.pastDueGracePeriodMs ?? 7 * 24 * 60 * 60 * 1000;
    if (!Number.isFinite(this.pastDueGracePeriodMs) || this.pastDueGracePeriodMs < 0) {
      throw new RangeError("pastDueGracePeriodMs must be a finite non-negative number");
    }
    this.logger = normalizeLogger(options?.logger);
    this.offerCache = new LRUCache<string, OfferCacheValue, OfferContext>({
      max: 100,
      ttl: 60_000,
      allowStale: false,
      fetchMethod: async (_, __, { context }) => {
        const offer = await this.store.resolveBillingOffer(
          context.provider,
          context.productId,
          context.priceId,
        );
        return { offer };
      },
    });
    this.financial = new BillingFinancialEventHandlers(
      store,
      this.logger,
      this.pastDueGracePeriodMs,
      (event) => this.resolveAccountId(event),
      (event) => this.handleSubscriptionRenewed(event),
      (event, status) => this.updateCheckoutIntentFromEvent(event, status),
      (event, graceEndsAt) =>
        this.applySubscriptionEvent(event, {
          action: "payment_failed_recorded",
          status: "past_due",
          graceEndsAt,
          graceExpiredAt: null,
        }),
    );
    this.handlerMap = {
      [BillingEventType.CUSTOMER_CREATED]: this.handleCustomerCreated.bind(this),
      [BillingEventType.CUSTOMER_UPDATED]: this.handleCustomerCreated.bind(this),
      [BillingEventType.CUSTOMER_DELETED]: this.handleCustomerDeleted.bind(this),
      [BillingEventType.CHECKOUT_COMPLETED]: this.handleCheckoutCompleted.bind(this),
      [BillingEventType.SUBSCRIPTION_CREATED]: this.handleSubscriptionCreated.bind(this),
      [BillingEventType.SUBSCRIPTION_UPDATED]: this.handleSubscriptionUpdated.bind(this),
      [BillingEventType.SUBSCRIPTION_ACTIVATED]: this.handleSubscriptionActivated.bind(this),
      [BillingEventType.SUBSCRIPTION_RENEWED]: this.handleSubscriptionRenewed.bind(this),
      [BillingEventType.SUBSCRIPTION_PLAN_CHANGED]: this.handleSubscriptionPlanChanged.bind(this),
      [BillingEventType.SUBSCRIPTION_CANCELLATION_SCHEDULED]:
        this.handleCancellationScheduled.bind(this),
      [BillingEventType.SUBSCRIPTION_CANCELLATION_UNSCHEDULED]:
        this.handleCancellationUnscheduled.bind(this),
      [BillingEventType.SUBSCRIPTION_CANCELED]: this.handleSubscriptionCanceled.bind(this),
      [BillingEventType.SUBSCRIPTION_EXPIRED]: this.handleSubscriptionExpired.bind(this),
      [BillingEventType.SUBSCRIPTION_PAUSED]: this.handleSubscriptionPaused.bind(this),
      [BillingEventType.SUBSCRIPTION_RESUMED]: this.handleSubscriptionResumed.bind(this),
      [BillingEventType.SUBSCRIPTION_TRIAL_WILL_END]: this.handleTrialWillEnd.bind(this),
      [BillingEventType.INVOICE_PAID]: this.financial.handleInvoicePaid.bind(this.financial),
      [BillingEventType.PAYMENT_SUCCEEDED]: this.financial.handlePaymentSucceeded.bind(
        this.financial,
      ),
      [BillingEventType.PAYMENT_FAILED]: this.financial.handlePaymentFailed.bind(this.financial),
      [BillingEventType.INVOICE_PAYMENT_FAILED]: this.financial.handlePaymentFailed.bind(
        this.financial,
      ),
      [BillingEventType.REFUND_CREATED]: this.financial.handleRefundCreated.bind(this.financial),
      [BillingEventType.REFUND_UPDATED]: this.financial.handleRefundCreated.bind(this.financial),
      [BillingEventType.REFUND_FAILED]: this.financial.handleRefundCreated.bind(this.financial),
      [BillingEventType.DISPUTE_CREATED]: this.financial.handleDisputeCreated.bind(this.financial),
      [BillingEventType.DISPUTE_CLOSED]: this.financial.handleDisputeClosed.bind(this.financial),
    };
  }

  getHandler(
    eventType: BillingEventType,
  ): ((event: BillingEvent) => Promise<BillingEventResult>) | undefined {
    return this.handlerMap[eventType];
  }

  async recordStaleInvoicePayment(event: BillingEvent): Promise<BillingEventResult> {
    return this.financial.recordStaleInvoicePayment(event);
  }

  invalidateOfferCache(): void {
    this.offerCache.clear();
  }

  async updateCheckoutIntentFromEvent(
    event: BillingEvent,
    status: "completed" | "failed" | "expired",
  ): Promise<void> {
    const intentId = z.string().safeParse(event.metadata?.checkout_intent_id).data;
    if (!intentId) return;
    const accountId = await this.resolveAccountId(event);
    if (!accountId) throw new Error("checkout_intent_account_unresolved");
    await this.store.updateCheckoutIntent(intentId, {
      status,
      expectedOwner: { provider: event.provider, accountId },
    });
  }

  /**
   * Resolve accountId from the event, mutating event.accountId so that
   * routeEvent's blanket fireEventCallback can read it. Each ingestBillingEvent
   * call creates a fresh event object, so mutation is safe.
   */
  private async resolveAccountId(event: BillingEvent): Promise<string | null> {
    if (event.accountId) return event.accountId;
    if (event.customer?.providerCustomerId) {
      const uid = await this.store.getBillingCustomer(
        event.provider,
        event.customer.providerCustomerId,
      );
      if (uid) {
        event.accountId = uid;
        return uid;
      }
    }
    if (event.subscription?.providerSubscriptionId) {
      const existing = await this.store.getBillingSubscription(
        event.provider,
        event.subscription.providerSubscriptionId,
      );
      if (existing?.userId) {
        event.accountId = existing.userId;
        return existing.userId;
      }
    }
    const providerPaymentId =
      event.payment?.providerPaymentId ??
      event.refund?.providerPaymentId ??
      event.dispute?.providerPaymentId ??
      null;
    if (providerPaymentId) {
      const payment = await this.store.getBillingPayment(event.provider, providerPaymentId);
      if (payment?.userId) {
        event.accountId = payment.userId;
        return payment.userId;
      }
    }
    return null;
  }

  private async resolveBillingOfferCached(
    provider: string,
    productId: string | null,
    priceId: string | null,
  ): Promise<BillingOfferResult | null> {
    const cacheKey = `${provider}:${productId ?? ""}:${priceId ?? ""}`;
    const result = await this.offerCache.fetch(cacheKey, {
      context: { provider, productId, priceId },
    });
    return result?.offer ?? null;
  }

  private async handleCustomerCreated(event: BillingEvent): Promise<BillingEventResult> {
    this.logger.info("[BillingService] handleCustomerCreated", {
      provider: event.provider,
      customerId: event.customer?.providerCustomerId,
    });
    if (event.customer?.providerCustomerId) {
      const uid = await this.resolveAccountId(event);
      if (uid) {
        await this.store.upsertBillingCustomer(
          event.provider,
          event.customer.providerCustomerId,
          uid,
          event.customer.email ?? null,
        );
      }
    }
    return { handled: true, action: "customer_created" };
  }

  private async handleCustomerDeleted(event: BillingEvent): Promise<BillingEventResult> {
    this.logger.info("[BillingService] handleCustomerDeleted", {
      provider: event.provider,
      customerId: event.customer?.providerCustomerId,
    });
    if (event.customer?.providerCustomerId) {
      const uid = await this.resolveAccountId(event);
      if (uid && this.provisioning) {
        await this.revokeCustomerAccess(uid);
      }
    }
    return { handled: true, action: "customer_deleted" };
  }

  private async handleCheckoutCompleted(event: BillingEvent): Promise<BillingEventResult> {
    this.logger.info("[BillingService] handleCheckoutCompleted", {
      provider: event.provider,
      eventId: event.eventId,
      hasAccountId: Boolean(event.accountId),
    });
    if (event.customer?.providerCustomerId) {
      const uid = await this.resolveAccountId(event);
      if (uid) {
        await this.store.upsertBillingCustomer(
          event.provider,
          event.customer.providerCustomerId,
          uid,
          event.customer.email ?? null,
        );
      }
    }
    if (event.subscription?.providerSubscriptionId) {
      return this.handleSubscriptionCreated(event);
    }
    await this.updateCheckoutIntentFromEvent(event, "completed");
    return { handled: true, action: "checkout_completed" };
  }

  private async getExistingSubscription(
    event: BillingEvent,
  ): Promise<BillingSubscriptionState | null> {
    if (!event.subscription?.providerSubscriptionId) return null;
    return this.store.getBillingSubscription(
      event.provider,
      event.subscription.providerSubscriptionId,
    );
  }

  private buildSubscriptionState(
    event: BillingEvent,
    userId: string,
    existing: BillingSubscriptionState | null,
    overrides?: SubscriptionStateOverrides,
  ): BillingSubscriptionState {
    if (!event.subscription) {
      throw new TypeError("billing subscription event requires subscription data");
    }
    const sub = event.subscription;
    const status = overrides?.status ?? sub.status ?? existing?.status ?? "incomplete";
    return {
      userId,
      billingEventId: event.billingEventId ?? null,
      provider: event.provider,
      providerSubscriptionId: sub.providerSubscriptionId,
      providerCustomerId:
        event.customer?.providerCustomerId ?? existing?.providerCustomerId ?? null,
      offerId: overrides?.offerId ?? existing?.offerId ?? null,
      offerKey: overrides?.offerKey ?? existing?.offerKey ?? null,
      plan: overrides?.plan ?? existing?.plan ?? null,
      status,
      currentPeriodStart: sub.periodStart ?? existing?.currentPeriodStart ?? null,
      currentPeriodEnd: sub.periodEnd ?? existing?.currentPeriodEnd ?? null,
      trialEnd: sub.trialEnd ?? existing?.trialEnd ?? null,
      cancelAt: sub.cancelAt ?? existing?.cancelAt ?? null,
      endedAt: ["incomplete_expired", "canceled", "expired"].includes(status)
        ? (sub.endedAt ?? existing?.endedAt ?? null)
        : null,
      graceEndsAt:
        status === "past_due"
          ? overrides && "graceEndsAt" in overrides
            ? (overrides.graceEndsAt ?? null)
            : (existing?.graceEndsAt ?? null)
          : null,
      graceExpiredAt:
        status === "past_due"
          ? overrides && "graceExpiredAt" in overrides
            ? (overrides.graceExpiredAt ?? null)
            : (existing?.graceExpiredAt ?? null)
          : null,
      providerUpdatedAt: event.occurredAt,
      cancelAtPeriodEnd:
        overrides?.cancelAtPeriodEnd ??
        sub.cancelAtPeriodEnd ??
        existing?.cancelAtPeriodEnd ??
        false,
      interval:
        overrides?.interval ??
        sub.interval ??
        z.string().safeParse(event.metadata?.billing_interval).data ??
        existing?.interval ??
        null,
      intervalCount:
        overrides?.intervalCount ?? sub.intervalCount ?? existing?.intervalCount ?? null,
      metadata:
        overrides?.metadata ??
        (event.metadata || existing?.metadata
          ? { ...(existing?.metadata ?? {}), ...(event.metadata ?? {}) }
          : null),
    };
  }

  private async resolveOfferAndKeys(
    event: BillingEvent,
    initial = false,
    accountId?: string | null,
  ): Promise<{
    offer: BillingOfferResult | null;
    offerId: string | null;
    offerKey: string | null;
    plan: string | null;
  }> {
    const refs = event.subscription?.refs;
    const rawIntentId = initial ? event.metadata?.checkout_intent_id : undefined;
    if (!refs) {
      if (rawIntentId !== undefined) throw new StoreError("checkout offer reference is missing");
      return { offer: null, offerId: null, offerKey: null, plan: null };
    }

    // Tier 1: Resolve by price/product ID
    const intentId = rawIntentId === undefined ? undefined : z.string().uuid().parse(rawIntentId);
    const resolvedAccountId = intentId ? (accountId ?? (await this.resolveAccountId(event))) : null;
    if (intentId && !resolvedAccountId) throw new StoreError("checkout account is missing");
    const offer =
      intentId && resolvedAccountId
        ? await this.store.resolveBillingOffer(
            event.provider,
            refs.productId ?? null,
            refs.priceId ?? null,
            { accountId: resolvedAccountId, intentId, lookupKey: refs.lookupKey },
          )
        : await this.resolveBillingOfferCached(
            event.provider,
            refs.productId ?? null,
            refs.priceId ?? null,
          );
    if (offer) {
      return {
        offer,
        offerId: offer.offerId,
        offerKey: offer.offerKey ?? null,
        plan: offer.plan ?? null,
      };
    }

    // Tier 2: Resolve by lookup_key
    if (refs.lookupKey) {
      const lookupOffer = await this.store.resolveBillingOfferByLookup(
        event.provider,
        refs.lookupKey,
      );
      if (lookupOffer) {
        return {
          offer: lookupOffer,
          offerId: lookupOffer.offerId,
          offerKey: lookupOffer.offerKey ?? null,
          plan: lookupOffer.plan ?? null,
        };
      }

      this.logger.error(
        `[BillingService] resolveOfferAndKeys: no offer found for ${event.provider}/${refs.lookupKey}`,
      );
    }

    return { offer: null, offerId: null, offerKey: null, plan: null };
  }

  private subscriptionPlanAnchor(
    event: BillingEvent,
    preserveAllowanceAnchor: boolean,
    preservedAllowanceAnchor: Date | string | null,
  ): Date | null {
    if (preserveAllowanceAnchor) {
      if (preservedAllowanceAnchor === null) return null;
      const anchor = new Date(preservedAllowanceAnchor);
      if (Number.isNaN(anchor.getTime())) return null;
      return anchor.getTime() > Date.now() ? new Date() : anchor;
    }

    const periodStart = event.subscription?.periodStart;
    if (!periodStart) return null;
    const anchor = new Date(periodStart);
    if (Number.isNaN(anchor.getTime())) {
      this.logger.warn("[BillingService] invalid periodStart; using database assignment time", {
        periodStart,
        userId: event.accountId ?? null,
      });
      return null;
    }
    return anchor;
  }

  private async reconcileSubscriptionEvent(
    uid: string,
    event: BillingEvent,
    expected: BillingSubscriptionState,
    options?: {
      preserveAllowanceAnchor?: boolean;
      preservedAllowanceAnchor?: Date | string | null;
    },
  ): Promise<SubscriptionEntitlementOutcome> {
    if (!event.subscription || !event.billingEventId) {
      throw new StoreError("subscription reconciliation requires a claimed billing event", {
        indeterminate: true,
        details: { provider: event.provider, providerEventId: event.eventId },
      });
    }

    const persisted = await this.store.getBillingSubscription(
      event.provider,
      event.subscription.providerSubscriptionId,
    );
    if (!persisted?.subscriptionId) {
      throw new StoreError("subscription reconciliation requires persisted subscription identity", {
        indeterminate: true,
        details: {
          provider: event.provider,
          providerSubscriptionId: event.subscription.providerSubscriptionId,
        },
      });
    }

    const applyEntitlement = this.provisioning !== null && this.autoSelectEntitlementSource;
    const planAssignedAt = this.subscriptionPlanAnchor(
      event,
      options?.preserveAllowanceAnchor ?? false,
      options?.preservedAllowanceAnchor ?? null,
    );
    const outcome = await this.store.reconcileSubscriptionEntitlement(
      uid,
      persisted.subscriptionId,
      event.billingEventId,
      expected.status,
      expected.providerUpdatedAt,
      planAssignedAt,
      applyEntitlement,
      `subscription_${expected.status}`,
    );
    this.logger.info("[BillingService] reconciled subscription entitlement", {
      applyEntitlement,
      outcome,
      provider: event.provider,
      providerSubscriptionId: event.subscription.providerSubscriptionId,
      userId: uid,
    });
    return outcome;
  }

  private async applySubscriptionEvent(
    event: BillingEvent,
    options: SubscriptionEventOptions,
  ): Promise<BillingEventResult> {
    const uid = await this.resolveAccountId(event);
    if (!uid) return { handled: false, error: "account_not_found" };
    if (!event.subscription?.providerSubscriptionId) {
      return { handled: false, error: "no_subscription_data" };
    }

    const existing = await this.getExistingSubscription(event);
    const resolved =
      options.resolveOffers === false
        ? { offer: null, offerId: null, offerKey: null, plan: null }
        : await this.resolveOfferAndKeys(event, !existing, uid);
    // Paddle sends subscription.updated for item changes and status-only
    // updates. Only a price transition can confirm a pending plan change.
    const isPlanChange =
      options.action === "subscription_plan_changed" ||
      (event.provider === "paddle" &&
        options.action === "subscription_updated" &&
        existing != null &&
        resolved.offerId != null &&
        existing.offerId !== resolved.offerId);
    const preservedAllowanceAnchor =
      isPlanChange && this.provisioning !== null
        ? ((await this.provisioning.getUserPlan(uid))?.planAssignedAt ?? null)
        : null;
    const pending = isPlanChange
      ? await this.store.getOpenBillingSubscriptionChange(
          event.provider,
          event.subscription.providerSubscriptionId,
        )
      : null;
    const metadata = isPlanChange
      ? {
          ...(existing?.metadata ?? {}),
          ...(event.metadata ?? {}),
          pendingPlanChange: null,
        }
      : undefined;
    const stateOverrides: SubscriptionStateOverrides = {
      status: options.status,
      cancelAtPeriodEnd: options.cancelAtPeriodEnd,
      offerKey: resolved.offerKey ?? existing?.offerKey ?? null,
      offerId: resolved.offerId ?? existing?.offerId ?? null,
      plan: resolved.plan ?? existing?.plan ?? null,
      interval: resolved.offer?.interval,
      intervalCount: resolved.offer?.intervalCount,
      metadata,
    };
    if (options.graceEndsAt !== undefined) stateOverrides.graceEndsAt = options.graceEndsAt;
    if (options.graceExpiredAt !== undefined) {
      stateOverrides.graceExpiredAt = options.graceExpiredAt;
    }
    const subscriptionState = this.buildSubscriptionState(event, uid, existing, stateOverrides);
    await this.store.upsertBillingSubscription(subscriptionState);
    const outcome = await this.reconcileSubscriptionEvent(uid, event, subscriptionState, {
      preserveAllowanceAnchor: isPlanChange,
      preservedAllowanceAnchor,
    });
    if (outcome === "stale") return { handled: true, action: "stale_subscription_event" };
    if (pending && (event.provider !== "paddle" || pending.toOfferId === resolved.offerId)) {
      await this.store.updateBillingSubscriptionChange(pending.id, {
        state: "applied",
      });
    }
    return { handled: true, action: isPlanChange ? "subscription_plan_changed" : options.action };
  }

  private async handleSubscriptionCreated(event: BillingEvent): Promise<BillingEventResult> {
    const uid = await this.resolveAccountId(event);
    this.logger.info("[BillingService] handleSubscriptionCreated", {
      eventId: event.eventId,
      provider: event.provider,
      hasAccountId: Boolean(uid),
    });
    if (!uid) return { handled: false, error: "account_not_found" };
    if (event.customer?.providerCustomerId) {
      await this.store.upsertBillingCustomer(
        event.provider,
        event.customer.providerCustomerId,
        uid,
        event.customer.email ?? null,
      );
    }
    if (!event.subscription?.providerSubscriptionId)
      return { handled: false, error: "no_subscription_data" };
    const subscriptionId = event.subscription.providerSubscriptionId;
    const existing = await this.getExistingSubscription(event);
    const blockingStatuses = new Set(["active", "trialing", "past_due", "incomplete"]);
    const existingForProvider =
      blockingStatuses.has(event.subscription.status ?? "incomplete") &&
      (await this.store.getUserSubscriptions(uid)).find(
        (candidate) =>
          candidate.provider === event.provider &&
          candidate.providerSubscriptionId !== subscriptionId &&
          blockingStatuses.has(candidate.status ?? ""),
      );
    if (existingForProvider) {
      await this.store.recordSubscriptionConflict({
        userId: uid,
        provider: event.provider,
        duplicateSubscriptionId: subscriptionId,
        existingSubscriptionId: existingForProvider.providerSubscriptionId,
        eventId: event.eventId,
        metadata: event.metadata ?? {},
      });
      return { handled: false, error: "subscription_conflict" };
    }
    const { offer, offerId, offerKey, plan } = await this.resolveOfferAndKeys(
      event,
      !existing,
      uid,
    );
    this.logger.debug("[BillingService] resolveOfferAndKeys", {
      offerKey,
      plan,
      eventId: event.eventId,
    });
    const subscriptionState = this.buildSubscriptionState(event, uid, existing, {
      status: event.subscription.status ?? "incomplete",
      cancelAtPeriodEnd: event.subscription.cancelAtPeriodEnd ?? false,
      offerKey: offerKey ?? existing?.offerKey ?? null,
      offerId: offerId ?? existing?.offerId ?? null,
      plan: plan ?? existing?.plan ?? null,
      interval: offer?.interval,
      intervalCount: offer?.intervalCount,
    });
    try {
      this.logger.debug("[BillingService] upserting subscription", {
        plan: subscriptionState.plan,
        eventId: event.eventId,
      });
      await this.store.upsertBillingSubscription(subscriptionState);
    } catch (error) {
      // The store serializes the account and identifies only the blocking
      // subscription conflict. Other uniqueness failures remain errors.
      if (
        !(error instanceof StoreError) ||
        error.details?.reason !== "blocking_subscription_conflict"
      )
        throw error;
      const concurrent = (await this.store.getUserSubscriptions(uid)).find(
        (candidate) =>
          candidate.provider === event.provider &&
          candidate.providerSubscriptionId !== subscriptionId &&
          blockingStatuses.has(candidate.status ?? ""),
      );
      if (!concurrent) throw error;
      await this.store.recordSubscriptionConflict({
        userId: uid,
        provider: event.provider,
        duplicateSubscriptionId: subscriptionId,
        existingSubscriptionId: concurrent.providerSubscriptionId,
        eventId: event.eventId,
        metadata: event.metadata ?? {},
      });
      return { handled: false, error: "subscription_conflict" };
    }
    const outcome = await this.reconcileSubscriptionEvent(uid, event, subscriptionState);
    if (outcome === "stale") {
      return {
        handled: true,
        action: "stale_subscription_event",
        subscriptionId,
      };
    }
    const status = event.subscription.status;
    if (["active", "trialing"].includes(status ?? "")) {
      await this.updateCheckoutIntentFromEvent(event, "completed");
    }
    return { handled: true, action: "subscription_created", subscriptionId };
  }

  private async handleSubscriptionUpdated(event: BillingEvent): Promise<BillingEventResult> {
    this.logger.info("[BillingService] handleSubscriptionUpdated", {
      provider: event.provider,
      eventId: event.eventId,
      subId: event.subscription?.providerSubscriptionId,
    });
    return this.applySubscriptionEvent(event, {
      action: "subscription_updated",
      status: event.subscription?.status,
      cancelAtPeriodEnd: event.subscription?.cancelAtPeriodEnd,
    });
  }

  private async handleSubscriptionActivated(event: BillingEvent): Promise<BillingEventResult> {
    this.logger.info("[BillingService] handleSubscriptionActivated", {
      provider: event.provider,
      eventId: event.eventId,
    });
    return this.applySubscriptionEvent(event, {
      action: "subscription_activated",
      status: "active",
    });
  }

  private async handleSubscriptionRenewed(event: BillingEvent): Promise<BillingEventResult> {
    const existing = await this.getExistingSubscription(event);
    const result = await this.applySubscriptionEvent(event, {
      action: "subscription_renewed",
      status: "active",
    });
    const financialGrant =
      (event.provider === "stripe" && event.eventType === BillingEventType.INVOICE_PAID) ||
      ((event.provider === "dodo" || event.provider === "paddle") &&
        event.eventType === BillingEventType.PAYMENT_SUCCEEDED) ||
      !["stripe", "dodo", "paddle"].includes(event.provider);
    if (
      result.handled &&
      financialGrant &&
      (result.action !== "stale_subscription_event" || event.payment || event.invoice)
    ) {
      const { offer } = await this.resolveOfferAndKeys(event, !existing);
      await this.grantSubscriptionCycle(event, offer);
    }
    return result;
  }

  private async handleSubscriptionPlanChanged(event: BillingEvent): Promise<BillingEventResult> {
    return this.applySubscriptionEvent(event, {
      action: "subscription_plan_changed",
      status: event.subscription?.status ?? "active",
    });
  }

  private async handleCancellationScheduled(event: BillingEvent): Promise<BillingEventResult> {
    return this.applySubscriptionEvent(event, {
      action: "cancellation_scheduled",
      cancelAtPeriodEnd: true,
      resolveOffers: false,
    });
  }

  private async handleCancellationUnscheduled(event: BillingEvent): Promise<BillingEventResult> {
    return this.applySubscriptionEvent(event, {
      action: "cancellation_unscheduled",
      cancelAtPeriodEnd: false,
      resolveOffers: false,
    });
  }

  private async handleSubscriptionCanceled(event: BillingEvent): Promise<BillingEventResult> {
    this.logger.info("[BillingService] handleSubscriptionCanceled", {
      provider: event.provider,
      eventId: event.eventId,
    });
    const uid = await this.resolveAccountId(event);
    if (!uid) return { handled: false, error: "account_not_found" };
    if (!event.subscription?.providerSubscriptionId)
      return { handled: false, error: "no_subscription_data" };
    const existing = await this.getExistingSubscription(event);
    const resolved = existing ? null : await this.resolveOfferAndKeys(event, true, uid);
    if (!existing && !resolved?.offerId) {
      throw new StoreError(
        `cannot persist cancellation for unknown subscription ${event.provider}/${event.subscription.providerSubscriptionId}: offer could not be resolved`,
        {
          retryable: true,
          details: {
            provider: event.provider,
            providerSubscriptionId: event.subscription.providerSubscriptionId,
          },
        },
      );
    }
    const subscriptionState = this.buildSubscriptionState(event, uid, existing, {
      status: "canceled",
      cancelAtPeriodEnd: event.subscription.cancelAtPeriodEnd ?? true,
      offerKey: resolved?.offerKey ?? existing?.offerKey ?? null,
      offerId: resolved?.offerId ?? existing?.offerId ?? null,
      plan: resolved?.plan ?? existing?.plan ?? null,
      interval: resolved?.offer?.interval,
      intervalCount: resolved?.offer?.intervalCount,
    });
    await this.store.upsertBillingSubscription(subscriptionState);
    const outcome = await this.reconcileSubscriptionEvent(uid, event, subscriptionState);
    if (outcome === "stale") return { handled: true, action: "stale_subscription_event" };
    return { handled: true, action: "subscription_canceled" };
  }

  private async handleSubscriptionExpired(event: BillingEvent): Promise<BillingEventResult> {
    return this.applySubscriptionEvent(event, {
      action: "subscription_expired",
      status: "expired",
      cancelAtPeriodEnd: event.subscription?.cancelAtPeriodEnd ?? true,
      resolveOffers: false,
    });
  }

  private async handleSubscriptionPaused(event: BillingEvent): Promise<BillingEventResult> {
    return this.applySubscriptionEvent(event, {
      action: "subscription_paused",
      status: "paused",
      resolveOffers: false,
    });
  }

  private async handleSubscriptionResumed(event: BillingEvent): Promise<BillingEventResult> {
    return this.applySubscriptionEvent(event, {
      action: "subscription_resumed",
      status: "active",
      cancelAtPeriodEnd: false,
    });
  }

  private async handleTrialWillEnd(event: BillingEvent): Promise<BillingEventResult> {
    // Resolve userId so routeEvent's blanket fireEventCallback has a useful value.
    await this.resolveAccountId(event);
    return { handled: true, action: "trial_will_end_notified" };
  }

  private async grantSubscriptionCycle(
    event: BillingEvent,
    offer: BillingOfferResult | null,
  ): Promise<void> {
    if (!event.billingEventId || !event.subscription) return;

    const subscription = await this.store.getBillingSubscription(
      event.provider,
      event.subscription.providerSubscriptionId,
    );
    if (!subscription?.subscriptionId) {
      throw new StoreError("subscription cycle grant requires a persisted subscription", {
        indeterminate: true,
        details: {
          provider: event.provider,
          providerSubscriptionId: event.subscription.providerSubscriptionId,
        },
      });
    }
    if (!offer && subscription.cycleGrantCredits === undefined) {
      throw new StoreError("subscription offer could not be resolved", { retryable: true });
    }
    const credits = offer
      ? offer.grant?.mode === "cycle_grant"
        ? offer.grant.credits
        : null
      : subscription.cycleGrantCredits;
    if (!credits || credits.lte(0)) return;
    const payment =
      event.payment?.providerPaymentId != null
        ? await this.store.getBillingPayment(event.provider, event.payment.providerPaymentId)
        : null;
    const posting = await this.store.grantBillingCredit({
      paymentId: payment?.id == null ? null : String(payment.id),
      subscriptionId: subscription.subscriptionId,
      configuredCredits: credits,
      quantity: 1,
      billingEventId: event.billingEventId,
    });
    if (posting.errorCode)
      throw new StoreError(`subscription cycle grant failed: ${posting.errorCode}`);
  }

  private async revokeCustomerAccess(uid: string): Promise<void> {
    if (!this.provisioning) return;
    const raw = await this.store.getActiveCatalogDocument();
    const terminalPlan = raw
      ? loadConfigFromDict(raw, this.store.providerEnvironment).catalog.subscriptionEndPlan
      : undefined;
    if (terminalPlan) {
      await this.provisioning.setUserPlan(uid, terminalPlan);
      return;
    }
    await this.provisioning.unsetUserPlan(uid);
  }
}

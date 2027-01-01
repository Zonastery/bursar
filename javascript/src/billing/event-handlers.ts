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
import { BillingEventType, BLOCKING_SUBSCRIPTION_STATUSES } from "./types/index.js";
import { BillingFinancialEventHandlers } from "./financial-event-handlers.js";
import { StoreError } from "../errors.js";
import type { BillingProvisioningPort, BillingServiceOptions } from "./service-types.js";
import type { JsonObject } from "../shared/json.js";
import { compareTimestamps } from "../shared/timestamp.js";

interface SubscriptionEventOptions {
  action: string;
  status?: BillingSubscriptionStatus | null;
  cancelAtPeriodEnd?: boolean | null;
  resolveOffers?: boolean;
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
}

function renewalStatus(event: BillingEvent): "trialing" | "active" {
  return event.subscription?.status === "trialing" ? "trialing" : "active";
}

interface TrialState {
  status: BillingSubscriptionStatus;
  trialEnd: string | null;
}

function trialState(
  event: BillingEvent,
  existing: BillingSubscriptionState | null,
  status?: BillingSubscriptionStatus | null,
): TrialState {
  const sub = event.subscription;
  let effective = status ?? sub?.status ?? existing?.status ?? "incomplete";
  const storedEnd = existing?.trialEnd ?? null;
  let reportedEnd = sub?.trialEnd ?? null;
  if (sub?.trialReported === false) {
    const started =
      existing != null &&
      existing.status !== "incomplete" &&
      existing.status !== "incomplete_expired";
    const knownEnd = started ? storedEnd : sub.status === "trialing" ? reportedEnd : null;
    const running = knownEnd != null && compareTimestamps(knownEnd, event.occurredAt) > 0;
    if (effective === "active" || effective === "trialing")
      effective = running ? "trialing" : "active";
    if (!running && (started || effective === "active" || effective === "trialing"))
      reportedEnd = null;
  }
  let trialEnd = reportedEnd ?? storedEnd;
  if (effective === "active" && trialEnd && compareTimestamps(trialEnd, event.occurredAt) > 0)
    trialEnd = event.occurredAt;
  return { status: effective, trialEnd };
}

export class BillingEventHandlers {
  private readonly provisioning: BillingProvisioningPort | null;
  private readonly autoSelectEntitlementSource: boolean;
  private readonly logger: NormalizedLogger;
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
    this.logger = normalizeLogger(options?.logger);
    this.financial = new BillingFinancialEventHandlers(
      store,
      this.logger,
      (event) => this.resolveAccountId(event),
      (event) => this.handleSubscriptionRenewed(event),
      (event, status) => this.updateCheckoutIntentFromEvent(event, status),
      (event) =>
        this.applySubscriptionEvent(event, {
          action: "payment_failed_recorded",
          status: "past_due",
          resolveOffers: false,
        }),
    );
    this.handlerMap = {
      [BillingEventType.CUSTOMER_CREATED]: this.handleCustomerCreated.bind(this),
      [BillingEventType.CUSTOMER_UPDATED]: this.handleCustomerCreated.bind(this),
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
      [BillingEventType.INVOICE_PAID]: this.financial.handleInvoiceDocument.bind(this.financial),
      [BillingEventType.INVOICE_CREATED]: this.financial.handleInvoiceDocument.bind(this.financial),
      [BillingEventType.INVOICE_FINALIZED]: this.financial.handleInvoiceDocument.bind(
        this.financial,
      ),
      [BillingEventType.INVOICE_FINALIZATION_FAILED]: this.financial.handleInvoiceDocument.bind(
        this.financial,
      ),
      [BillingEventType.INVOICE_PAYMENT_ACTION_REQUIRED]: this.financial.handleInvoiceDocument.bind(
        this.financial,
      ),
      [BillingEventType.INVOICE_VOIDED]: this.financial.handleInvoiceDocument.bind(this.financial),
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
      [BillingEventType.DISPUTE_CREATED]: this.financial.handleDispute.bind(this.financial),
      [BillingEventType.DISPUTE_CLOSED]: this.financial.handleDispute.bind(this.financial),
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

  private async upsertCustomer(event: BillingEvent): Promise<void> {
    if (!event.customer?.providerCustomerId) return;
    const userId = await this.resolveAccountId(event);
    if (!userId) return;
    await this.store.upsertBillingCustomer(
      event.provider,
      event.customer.providerCustomerId,
      userId,
      event.customer.email ?? null,
    );
  }

  private async handleCustomerCreated(event: BillingEvent): Promise<BillingEventResult> {
    this.logger.info("[BillingService] handleCustomerCreated", {
      provider: event.provider,
      customerId: event.customer?.providerCustomerId,
    });
    await this.upsertCustomer(event);
    return {
      handled: true,
      action:
        event.eventType === BillingEventType.CUSTOMER_CREATED
          ? "customer_created"
          : "customer_updated",
    };
  }

  private async handleCheckoutCompleted(event: BillingEvent): Promise<BillingEventResult> {
    this.logger.info("[BillingService] handleCheckoutCompleted", {
      provider: event.provider,
      eventId: event.eventId,
      hasAccountId: Boolean(event.accountId),
    });
    if (event.subscription?.providerSubscriptionId) {
      return this.handleSubscriptionCreated(event);
    }
    await this.upsertCustomer(event);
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
    const { status, trialEnd } = trialState(event, existing, overrides?.status);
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
      trialEnd,
      cancelAt: sub.cancelAt ?? existing?.cancelAt ?? null,
      endedAt: ["incomplete_expired", "canceled", "expired"].includes(status)
        ? (sub.endedAt ?? existing?.endedAt ?? null)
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
        : await this.store.resolveBillingOffer(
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

  private async reconcileSubscriptionEvent(
    uid: string,
    event: BillingEvent,
    expected: BillingSubscriptionState,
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
    const outcome = await this.store.reconcileSubscriptionEntitlement(
      uid,
      persisted.subscriptionId,
      event.billingEventId,
      expected.status,
      expected.providerUpdatedAt,
      event.subscription.periodStart ?? null,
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
    if (!existing && (options.status ?? event.subscription.status) === "incomplete_expired") {
      await this.updateCheckoutIntentFromEvent(event, "failed");
      return { handled: true, action: options.action };
    }
    const resolved =
      options.resolveOffers === false && existing != null
        ? { offer: null, offerId: null, offerKey: null, plan: null }
        : await this.resolveOfferAndKeys(event, !existing, uid);
    if (options.action === "subscription_plan_changed" && !resolved.offer) {
      throw new StoreError("Subscription plan change offer could not be resolved", {
        retryable: true,
      });
    }
    const isPlanChange =
      options.action === "subscription_plan_changed" ||
      (event.provider === "paddle" &&
        options.action === "subscription_updated" &&
        existing != null &&
        resolved.offerKey != null &&
        existing.offerKey !== resolved.offerKey);
    const stateOverrides: SubscriptionStateOverrides = {
      status: options.status,
      cancelAtPeriodEnd: options.cancelAtPeriodEnd,
      offerKey: resolved.offerKey ?? existing?.offerKey ?? null,
      offerId: resolved.offerId ?? existing?.offerId ?? null,
      plan: resolved.plan ?? existing?.plan ?? null,
      interval: resolved.offer?.interval,
      intervalCount: resolved.offer?.intervalCount,
    };
    const subscriptionState = this.buildSubscriptionState(event, uid, existing, stateOverrides);
    await this.store.upsertBillingSubscription(subscriptionState);
    const outcome = await this.reconcileSubscriptionEvent(uid, event, subscriptionState);
    if (outcome === "stale") return { handled: true, action: "stale_subscription_event" };
    if (subscriptionState.status === "incomplete_expired")
      await this.updateCheckoutIntentFromEvent(event, "failed");
    await this.applyResolvedChange(event, resolved.offerKey);
    return { handled: true, action: isPlanChange ? "subscription_plan_changed" : options.action };
  }

  private async applyResolvedChange(event: BillingEvent, offerKey: string | null): Promise<void> {
    if (!offerKey || !event.subscription) return;
    const pending = await this.store.getOpenBillingSubscriptionChange(
      event.provider,
      event.subscription.providerSubscriptionId,
    );
    if (pending && pending.toOffer.offerKey === offerKey) {
      await this.store.updateBillingSubscriptionChange(pending.id, {
        state: "applied",
      });
    }
  }

  private async recordSubscriptionConflict(
    event: BillingEvent,
    userId: string,
    subscriptionId: string,
  ): Promise<boolean> {
    const current = (await this.store.getUserSubscriptions(userId)).find(
      (candidate) =>
        candidate.provider === event.provider &&
        candidate.providerSubscriptionId !== subscriptionId &&
        BLOCKING_SUBSCRIPTION_STATUSES.has(candidate.status),
    );
    if (!current) return false;
    await this.store.recordSubscriptionConflict({
      userId,
      provider: event.provider,
      duplicateSubscriptionId: subscriptionId,
      existingSubscriptionId: current.providerSubscriptionId,
      eventId: event.eventId,
      metadata: event.metadata ?? {},
    });
    return true;
  }

  private async handleSubscriptionCreated(event: BillingEvent): Promise<BillingEventResult> {
    const uid = await this.resolveAccountId(event);
    this.logger.info("[BillingService] handleSubscriptionCreated", {
      eventId: event.eventId,
      provider: event.provider,
      hasAccountId: Boolean(uid),
    });
    if (!uid) return { handled: false, error: "account_not_found" };
    await this.upsertCustomer(event);
    if (!event.subscription?.providerSubscriptionId)
      return { handled: false, error: "no_subscription_data" };
    const subscriptionId = event.subscription.providerSubscriptionId;
    const existing = await this.getExistingSubscription(event);
    if (
      BLOCKING_SUBSCRIPTION_STATUSES.has(event.subscription.status ?? "incomplete") &&
      (await this.recordSubscriptionConflict(event, uid, subscriptionId))
    ) {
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
      if (!(await this.recordSubscriptionConflict(event, uid, subscriptionId))) throw error;
      return { handled: false, error: "subscription_conflict" };
    }
    const outcome = await this.reconcileSubscriptionEvent(uid, event, subscriptionState);
    const status = event.subscription.status;
    if (["active", "trialing"].includes(status ?? "")) {
      await this.updateCheckoutIntentFromEvent(event, "completed");
    }
    if (outcome === "stale") {
      return {
        handled: true,
        action: "stale_subscription_event",
        subscriptionId,
      };
    }
    await this.applyResolvedChange(event, offerKey);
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
    const status = trialState(event, existing, renewalStatus(event)).status;
    const result = await this.applySubscriptionEvent(event, {
      action: "subscription_renewed",
      status,
    });
    const financialGrant =
      (event.provider === "stripe" && event.eventType === BillingEventType.INVOICE_PAID) ||
      ((event.provider === "dodo" || event.provider === "paddle") &&
        event.eventType === BillingEventType.PAYMENT_SUCCEEDED) ||
      !["stripe", "dodo", "paddle"].includes(event.provider);
    if (
      result.handled &&
      financialGrant &&
      status !== "trialing" &&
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
      status: renewalStatus(event),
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
    if (subscription.status === "trialing") return;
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
}

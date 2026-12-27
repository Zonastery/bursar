import { z } from "zod";

import { StoreError } from "../errors.js";
import { boundedDiagnosticMessage, persistedDiagnosticSummary } from "../shared/diagnostics.js";
import type { LogContext, NormalizedLogger } from "../shared/logger.js";
import { normalizeLogger } from "../shared/logger.js";
import type { BillingStore } from "./billing-store.js";
import type { BillingEvent, BillingEventHandler, BillingEventResult } from "./types/index.js";
import { assertBillingEvent, BillingEventType } from "./types/index.js";
import { BillingEventHandlers } from "./event-handlers.js";
import type { BillingServiceOptions } from "./service-types.js";

export class BillingEventProcessor {
  private readonly eventHandlers: Partial<Record<BillingEventType, BillingEventHandler>>;
  private readonly logger: NormalizedLogger;
  private readonly handlers: BillingEventHandlers;
  private readonly IGNORED_EVENT_TYPES: Set<BillingEventType> = new Set([
    BillingEventType.CHECKOUT_EXPIRED,
    BillingEventType.INVOICE_UPCOMING,
  ]);

  get hasProvisioning(): boolean {
    return this.handlers.hasProvisioning;
  }

  constructor(
    private readonly store: BillingStore,
    private readonly options?: BillingServiceOptions,
  ) {
    this.eventHandlers = options?.eventHandlers ?? {};
    this.logger = normalizeLogger(options?.logger);
    this.handlers = new BillingEventHandlers(store, options);
  }

  /** Invalidate the offer cache so the next resolution call re-fetches fresh data. */
  invalidateOfferCache(): void {
    this.handlers.invalidateOfferCache();
  }

  // Paddle.js custom_data can be supplied by the client and copied to later
  // transactions. Bind initial events to the server-created checkout and all
  // later events to persisted ownership before taking a finite event claim.
  private async bindPaddleEvent(event: BillingEvent): Promise<string | null> {
    const paymentId = event.refund?.providerPaymentId ?? event.dispute?.providerPaymentId;
    if (paymentId) {
      const payment = await this.store.getBillingPayment(event.provider, paymentId);
      if (payment?.status !== "succeeded") return "subscription_lifecycle_pending";
      event.accountId = payment.userId;
      return null;
    }

    const created = event.eventType === BillingEventType.SUBSCRIPTION_CREATED;
    const transactionId = z.string().min(1).safeParse(event.metadata?.paddle_transaction_id).data;
    if (created || !event.subscription || transactionId) {
      const intentId = z.guid().safeParse(event.metadata?.checkout_intent_id).data;
      const accountId = z.guid().safeParse(event.accountId).data;
      if (
        !transactionId ||
        !intentId ||
        !accountId ||
        (event.payment && event.payment.providerPaymentId !== transactionId)
      )
        return "invalid_request";
      if (!this.store.checkoutSessionMatches) {
        throw new StoreError("Paddle requires checkout session verification");
      }
      if (
        !(await this.store.checkoutSessionMatches(
          intentId,
          accountId,
          event.provider,
          transactionId,
        ))
      )
        return "subscription_lifecycle_pending";
    }
    if (event.subscription && !created) {
      const subscription = await this.store.getBillingSubscription(
        event.provider,
        event.subscription.providerSubscriptionId,
      );
      if (!subscription) return "subscription_lifecycle_pending";
      if (event.accountId && subscription.userId !== event.accountId) return "invalid_request";
      event.accountId = subscription.userId;
    }
    return null;
  }

  async ingestBillingEvent(event: BillingEvent): Promise<BillingEventResult> {
    assertBillingEvent(event);
    if (event.provider === "paddle") {
      event = { ...event };
      const error = await this.bindPaddleEvent(event);
      if (error) return { handled: false, error };
    }
    // Dodo can deliver the receipt before the lifecycle event. Never create a
    // subscription from that receipt: lifecycle handling owns duplicate checks,
    // period dates and activation callbacks. Defer before claiming so provider
    // retries cannot exhaust the event's finite claim-attempt budget.
    if (
      event.provider === "dodo" &&
      event.eventType === BillingEventType.PAYMENT_SUCCEEDED &&
      event.payment?.purpose === "subscription" &&
      event.subscription &&
      event.subscription.cyclePayment !== false &&
      !(await this.store.getBillingSubscription(
        event.provider,
        event.subscription.providerSubscriptionId,
      ))
    ) {
      this.logger.warn("[BillingService] payment awaits subscription lifecycle", {
        provider: event.provider,
        eventId: event.eventId,
        providerSubscriptionId: event.subscription.providerSubscriptionId,
      });
      return { handled: false, error: "subscription_lifecycle_pending" };
    }
    this.logger.debug("[BillingService] ingestBillingEvent", {
      eventId: event.eventId,
      provider: event.provider,
      eventType: event.eventType,
    });
    const claimEnvelope = Object.fromEntries(
      Object.entries(event).filter(
        ([key, value]) =>
          key !== "occurredAt" &&
          key !== "raw" &&
          key !== "billingEventId" &&
          key !== "dodoIdentityVersion" &&
          value !== undefined,
      ),
    );
    if (event.provider === "dodo" && event.dodoIdentityVersion) {
      claimEnvelope.__bursarDodoIdentity = event.dodoIdentityVersion;
    }
    const claimDocument = z.record(z.string(), z.json()).parse(claimEnvelope);
    const claim = await this.store.claimBillingEvent(
      event.provider,
      event.eventId,
      event.eventType,
      claimDocument,
    );
    this.logger.debug("[BillingService] claim status", {
      status: claim.status,
      eventId: event.eventId,
    });

    if (claim.status === "duplicate") {
      this.logger.debug("[BillingService] duplicate event", {
        eventId: event.eventId,
      });
      return { handled: true, action: "duplicate" };
    }
    if (claim.status === "busy") {
      this.logger.debug("[BillingService] event is already processing", {
        eventId: event.eventId,
      });
      return { handled: false, error: "claim_busy" };
    }
    if (
      claim.status === "invalid_request" ||
      claim.status === "idempotency_conflict" ||
      claim.status === "max_retries_exceeded"
    ) {
      const rejectionContext: LogContext = {
        status: claim.status,
        eventId: event.eventId,
      };
      if (claim.status !== "invalid_request") {
        rejectionContext.billingEventId = claim.billingEventId;
      }
      this.logger.warn("[BillingService] permanent claim rejection", rejectionContext);
      return { handled: false, error: claim.status };
    }
    if (claim.status === "retry") {
      this.logger.warn("[BillingService] claim retry", {
        eventId: event.eventId,
      });
      return { handled: false, error: "claim_failed_retry" };
    }

    if (
      event.eventType === BillingEventType.PAYMENT_SUCCEEDED ||
      event.eventType === BillingEventType.PAYMENT_FAILED ||
      event.eventType === BillingEventType.INVOICE_PAYMENT_FAILED ||
      event.eventType === BillingEventType.INVOICE_PAID
    ) {
      const routedEvent = { ...event, billingEventId: claim.billingEventId };
      let result: BillingEventResult;
      try {
        result = await this.store.withBillingEventTransaction(async (store) => {
          const handlers = new BillingEventHandlers(store, this.options);
          const outcome =
            event.eventType === BillingEventType.INVOICE_PAID
              ? "paid"
              : event.eventType === BillingEventType.PAYMENT_FAILED ||
                  event.eventType === BillingEventType.INVOICE_PAYMENT_FAILED
                ? "failed"
                : null;
          const accepted =
            outcome && event.invoice && event.subscription?.cyclePayment !== false
              ? await store.observeBillingInvoiceOutcome(
                  event.provider,
                  event.invoice.providerInvoiceId,
                  outcome,
                )
              : true;
          const result = accepted
            ? await this.routeEvent(routedEvent, handlers)
            : await handlers.recordStaleInvoicePayment(routedEvent);
          if (!result.handled) throw new PaymentEventRejected(result);
          if (
            !(await store.completeBillingEvent(event.provider, event.eventId, claim.claimToken))
          ) {
            throw new PaymentEventRejected({
              handled: false,
              error: "billing_event_completion_rejected",
            });
          }
          return result;
        });
      } catch (cause) {
        if (cause instanceof PaymentEventRejected) {
          const message = boundedDiagnosticMessage(cause.result.error, "billing_event_not_handled");
          await this.recordBillingEventFailure(event, claim.claimToken, message, false, true);
          return { ...cause.result, error: message };
        }
        return this.recordBillingEventFailure(event, claim.claimToken, cause);
      }
      if (result.action !== "stale_payment_event" && result.action !== "stale_subscription_event") {
        await this.fireEventHandlers(routedEvent, routedEvent.accountId ?? null);
      }
      return result;
    }

    const routedEvent = { ...event, billingEventId: claim.billingEventId };
    let result: BillingEventResult;
    try {
      result = await this.routeEvent(routedEvent);
      this.logger.debug("[BillingService] routeEvent result", {
        handled: result.handled,
        action: result.action ?? null,
        error: result.error ?? null,
        eventId: event.eventId,
      });
    } catch (cause: unknown) {
      return this.recordBillingEventFailure(event, claim.claimToken, cause);
    }

    if (!result.handled) {
      const message = boundedDiagnosticMessage(result.error, "billing_event_not_handled");
      await this.recordBillingEventFailure(event, claim.claimToken, message, false, true);
      return { ...result, error: message };
    }

    let completed: boolean;
    try {
      completed = await this.store.completeBillingEvent(
        event.provider,
        event.eventId,
        claim.claimToken,
      );
    } catch (cause: unknown) {
      return this.recordBillingEventFailure(event, claim.claimToken, cause);
    }

    if (!completed) {
      return this.recordBillingEventFailure(
        event,
        claim.claimToken,
        "billing_event_completion_rejected",
        true,
        true,
      );
    }
    if (
      result.action !== "ignored" &&
      result.action !== "stale_subscription_event" &&
      result.action !== "stale_payment_event"
    ) {
      await this.fireEventHandlers(routedEvent, routedEvent.accountId ?? null);
    }
    return result;
  }

  private async recordBillingEventFailure(
    event: BillingEvent,
    claimToken: string,
    cause: unknown,
    logAsError = true,
    trustedCode = false,
  ): Promise<BillingEventResult> {
    const message = trustedCode
      ? boundedDiagnosticMessage(cause, "billing_event_processing_failed")
      : persistedDiagnosticSummary(cause, "billing_event_processing_failed");
    const log = logAsError ? this.logger.error : this.logger.warn;
    log(`[BillingService] failed to handle billing event ${event.provider}/${event.eventId}`, {
      error: message,
    });
    const failed = await this.store.failBillingEvent(
      event.provider,
      event.eventId,
      claimToken,
      message,
    );
    if (!failed) {
      this.logger.warn("[BillingService] billing event failure was not persisted", {
        provider: event.provider,
        eventId: event.eventId,
      });
    }
    return { handled: false, error: message };
  }

  private async routeEvent(
    event: BillingEvent,
    handlers = this.handlers,
  ): Promise<BillingEventResult> {
    const handler = handlers.getHandler(event.eventType);
    if (!handler) {
      if (this.IGNORED_EVENT_TYPES.has(event.eventType)) {
        if (event.eventType === BillingEventType.CHECKOUT_EXPIRED) {
          await handlers.updateCheckoutIntentFromEvent(event, "expired");
        }
        return { handled: true, action: "ignored" };
      }
      return { handled: false, error: "unhandled_event_type" };
    }
    return handler(event);
  }

  private async fireEventHandlers(event: BillingEvent, accountId: string | null): Promise<void> {
    if (!accountId) return;
    const handler = this.eventHandlers[event.eventType];
    if (!handler) return;
    try {
      await handler(event, accountId);
    } catch (cause: unknown) {
      this.logger.error(
        `[BillingService] event handler failed for ${event.provider}/${event.eventId}`,
        {
          error: persistedDiagnosticSummary(cause, "billing_event_callback_failed"),
        },
      );
    }
  }
}

class PaymentEventRejected extends Error {
  constructor(readonly result: BillingEventResult) {
    super(result.error ?? "billing_event_not_handled");
  }
}

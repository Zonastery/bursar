import type { NormalizedLogger } from "../shared/logger.js";
import type { BillingStore } from "./billing-store.js";
import type { JsonObject } from "../shared/json.js";
import { compareTimestamps } from "../shared/timestamp.js";
import type { BillingEvent, BillingEventResult, BillingTopupResult } from "./types/index.js";

export class BillingFinancialEventHandlers {
  constructor(
    private readonly store: BillingStore,
    private readonly logger: NormalizedLogger,
    private readonly pastDueGracePeriodMs: number,
    private readonly resolveAccountId: (event: BillingEvent) => Promise<string | null>,
    private readonly handleSubscriptionRenewed: (
      event: BillingEvent,
    ) => Promise<BillingEventResult>,
    private readonly updateCheckoutIntentFromEvent: (
      event: BillingEvent,
      status: "completed" | "failed" | "expired",
    ) => Promise<void>,
    private readonly applyPastDueSubscription: (
      event: BillingEvent,
      graceEndsAt: string,
    ) => Promise<BillingEventResult>,
  ) {}

  async handleInvoicePaid(event: BillingEvent): Promise<BillingEventResult> {
    this.logger.info("[BillingService] handleInvoicePaid", {
      provider: event.provider,
      eventId: event.eventId,
      invoiceId: event.invoice?.providerInvoiceId,
    });
    if (!event.invoice || event.invoice.status !== "paid") {
      return { handled: false, error: "invalid_paid_invoice" };
    }
    const uid = await this.resolveAccountId(event);
    if (!uid) return { handled: false, error: "account_not_found" };
    const renewalResult =
      event.subscription && event.subscription.cyclePayment !== false
        ? await this.handleSubscriptionRenewed(event)
        : { handled: true, action: "invoice_paid" };
    if (!renewalResult.handled) return renewalResult;
    if (uid) {
      await this.store.upsertBillingInvoice({
        provider: event.provider,
        providerInvoiceId: event.invoice.providerInvoiceId,
        providerSubscriptionId: event.subscription?.providerSubscriptionId,
        userId: uid,
        status: event.invoice.status,
        amountPaidMinor: event.invoice.amountPaidMinor,
        amountDueMinor: event.invoice.amountDueMinor,
        currency: event.invoice.currency,
        periodStart: event.invoice.periodStart,
        periodEnd: event.invoice.periodEnd,
        metadata: event.metadata,
        providerUpdatedAt: event.occurredAt,
      });
    }
    if (event.subscription?.cyclePayment !== false) {
      await this.updateCheckoutIntentFromEvent(event, "completed");
    }
    return renewalResult;
  }

  async handlePaymentSucceeded(event: BillingEvent): Promise<BillingEventResult> {
    this.logger.info("[BillingService] handlePaymentSucceeded", {
      provider: event.provider,
      eventId: event.eventId,
      amountMinor: event.payment?.amountMinor,
    });
    if (!event.payment) return { handled: false, error: "no_payment_data" };

    const uid = await this.resolveAccountId(event);
    if (!uid) {
      return { handled: false, error: "account_not_found" };
    }
    const refs = event.payment.refs;
    const intentId =
      event.payment.purpose === "credit_topup" ? event.metadata?.checkout_intent_id : null;
    const attemptId =
      event.payment.purpose === "credit_topup" ? event.metadata?.auto_recharge_attempt_id : null;
    if (
      (intentId != null && (typeof intentId !== "string" || !uid)) ||
      (attemptId != null && (typeof attemptId !== "string" || !uid))
    ) {
      return { handled: false, error: "invalid_checkout_intent" };
    }
    let topupConfig: BillingTopupResult | null = null;
    if (event.payment.purpose === "credit_topup" && refs) {
      topupConfig = await this.store.resolveCreditTopup(
        event.provider,
        refs.productId ?? null,
        refs.priceId ?? null,
        typeof intentId === "string" ? intentId : undefined,
        uid,
        event.payment.providerPaymentId,
        typeof attemptId === "string" ? attemptId : undefined,
        event.billingEventId,
      );
    }
    if (event.payment.purpose === "credit_topup" && !topupConfig) {
      return { handled: false, error: "topup_reference_unresolved" };
    }

    let paymentId: string | null = null;
    if (uid) {
      const subscriptionInvoiceId =
        event.payment.purpose === "subscription" && event.subscription
          ? (event.invoice?.providerInvoiceId ?? event.payment.providerPaymentId)
          : null;
      const paymentMetadata: JsonObject | null =
        topupConfig && event.payment.purpose === "credit_topup"
          ? { credits_per_unit: topupConfig.creditsPerUnit.toString() }
          : null;
      paymentId = await this.store.upsertBillingPayment({
        billingEventId: event.billingEventId,
        provider: event.provider,
        providerPaymentId: event.payment.providerPaymentId,
        providerInvoiceId: subscriptionInvoiceId,
        userId: uid,
        amountMinor: event.payment.amountMinor,
        taxMinor: event.payment.taxMinor,
        currency: event.payment.currency,
        purpose: event.payment.purpose,
        topupId: topupConfig?.topupId ?? null,
        status: event.payment.status,
        providerUpdatedAt: event.occurredAt,
        metadata: paymentMetadata,
      });

      const payment = await this.store.getBillingPayment(
        event.provider,
        event.payment.providerPaymentId,
      );
      if (!payment) return { handled: false, error: "payment_not_found" };
      if (payment.status !== "succeeded") {
        return { handled: true, action: "stale_payment_event" };
      }

      // Dodo represents subscription receipts as payment.succeeded events,
      // while Stripe emits invoice.paid. Materialize the Dodo payment as a
      // paid invoice so invoice history is provider-agnostic.
      if (subscriptionInvoiceId && event.subscription) {
        if (event.subscription.cyclePayment !== false) {
          const renewalResult = await this.handleSubscriptionRenewed(event);
          if (!renewalResult.handled) return renewalResult;
        }
        await this.store.upsertBillingInvoice({
          provider: event.provider,
          providerInvoiceId: subscriptionInvoiceId,
          providerSubscriptionId: event.subscription.providerSubscriptionId,
          userId: uid,
          status: "paid",
          amountPaidMinor: event.payment.amountMinor,
          amountDueMinor: event.payment.amountMinor,
          currency: event.payment.currency,
          periodStart: event.subscription.periodStart,
          periodEnd: event.subscription.periodEnd,
          metadata: event.metadata,
          providerUpdatedAt: event.occurredAt,
        });
      }
    }

    if (topupConfig && event.payment.purpose === "credit_topup" && uid) {
      if (event.payment.currency !== topupConfig.currency) {
        return { handled: false, error: "topup_currency_mismatch" };
      }
      // Payment amounts exclude tax; inclusive catalog prices include it.
      const chargeAmount =
        topupConfig.taxBehavior === "inclusive"
          ? event.payment.amountMinor + event.payment.taxMinor
          : event.payment.amountMinor;
      if (!Number.isSafeInteger(chargeAmount)) {
        return { handled: false, error: "topup_amount_out_of_bounds" };
      }
      if (chargeAmount < topupConfig.minAmountMinor || chargeAmount > topupConfig.maxAmountMinor) {
        this.logger.warn(
          `[BillingService] topup amount ${event.payment.amountMinor} exceeds cap ${topupConfig.maxAmountMinor} for topup key ${topupConfig.topupKey} (user ${uid})`,
        );
        return { handled: false, error: "topup_amount_out_of_bounds" };
      }
      const quantity = topupConfig.amountMinor <= 0 ? 0 : chargeAmount / topupConfig.amountMinor;
      if (
        !paymentId ||
        !Number.isSafeInteger(quantity) ||
        quantity < topupConfig.minQuantity ||
        quantity > topupConfig.maxQuantity ||
        !topupConfig.creditsPerUnit.gt(0)
      ) {
        return { handled: false, error: "invalid_topup_quantity" };
      }
      const grantId = await this.store.createBillingCreditGrant({
        paymentId,
        topupId: topupConfig.topupId,
        configuredCredits: topupConfig.creditsPerUnit,
        quantity,
      });
      const posting = await this.store.grantBillingCredit(
        grantId,
        `billing:payment:${paymentId}:topup`,
      );
      if (posting.errorCode) return { handled: false, error: posting.errorCode };
      const matchedAttempt = await this.store.updateAutoRechargeAttemptByProviderPayment({
        provider: event.provider,
        providerPaymentId: event.payment.providerPaymentId,
        expectedAttemptId: typeof attemptId === "string" ? attemptId : undefined,
        expectedUserId: typeof attemptId === "string" ? uid : undefined,
        state: "succeeded",
      });
      if (attemptId && !matchedAttempt) {
        return { handled: false, error: "recharge_payment_not_bound" };
      }
    }

    if (event.subscription?.cyclePayment !== false) {
      await this.updateCheckoutIntentFromEvent(event, "completed");
    }

    return { handled: true, action: "payment_succeeded" };
  }

  /** A settled invoice can still have a distinct failed payment attempt. */
  async recordStaleInvoicePayment(event: BillingEvent): Promise<BillingEventResult> {
    const payment = event.payment;
    const invoiceId = event.invoice?.providerInvoiceId;
    if (!payment || !invoiceId || payment.providerPaymentId === invoiceId) {
      return { handled: true, action: "stale_payment_event" };
    }
    const uid = await this.resolveAccountId(event);
    if (!uid) return { handled: false, error: "account_not_found" };
    const existing = await this.store.getBillingPayment(event.provider, payment.providerPaymentId);
    if (!existing || existing.status === "pending" || existing.status === "requires_action") {
      await this.store.upsertBillingPayment({
        provider: event.provider,
        providerPaymentId: payment.providerPaymentId,
        providerInvoiceId: invoiceId,
        userId: uid,
        amountMinor: payment.amountMinor,
        taxMinor: payment.taxMinor,
        currency: payment.currency,
        purpose: payment.purpose,
        status: "failed",
        providerUpdatedAt: event.occurredAt,
      });
    }
    return { handled: true, action: "stale_payment_event" };
  }

  async handlePaymentFailed(event: BillingEvent): Promise<BillingEventResult> {
    this.logger.info("[BillingService] handlePaymentFailed", {
      provider: event.provider,
      eventId: event.eventId,
    });
    if (event.eventType === "invoice.payment_failed" && !event.invoice) {
      return { handled: false, error: "no_invoice_data" };
    }
    if (!event.payment && event.eventType !== "invoice.payment_failed") {
      return { handled: false, error: "no_payment_data" };
    }
    const uid = await this.resolveAccountId(event);
    if (!uid) return { handled: false, error: "account_not_found" };
    if (event.payment) {
      await this.store.upsertBillingPayment({
        provider: event.provider,
        providerPaymentId: event.payment.providerPaymentId,
        providerInvoiceId: event.invoice?.providerInvoiceId ?? null,
        userId: uid,
        amountMinor: event.payment.amountMinor,
        taxMinor: event.payment.taxMinor,
        currency: event.payment.currency,
        purpose: event.payment.purpose,
        status: event.payment.status,
        providerUpdatedAt: event.occurredAt,
      });
      const payment = await this.store.getBillingPayment(
        event.provider,
        event.payment.providerPaymentId,
      );
      if (!payment) return { handled: false, error: "payment_not_found" };
      if (
        (payment.status !== "failed" && payment.status !== "canceled") ||
        compareTimestamps(payment.providerUpdatedAt, event.occurredAt) > 0
      ) {
        return { handled: true, action: "stale_payment_event" };
      }
    }
    if (uid && event.subscription && event.subscription.cyclePayment !== false) {
      const existing = await this.store.getBillingSubscription(
        event.provider,
        event.subscription.providerSubscriptionId,
      );
      // A different invoice may fail at the same provider timestamp as a paid
      // receipt. Preserve the payment fact, but do not overwrite subscription
      // state when the provider has not supplied an ordering between them.
      if (
        existing &&
        existing.status !== "past_due" &&
        compareTimestamps(existing.providerUpdatedAt, event.occurredAt) === 0
      ) {
        return { handled: true, action: "stale_subscription_event" };
      }
      const occurredAt = new Date(event.occurredAt);
      if (Number.isNaN(occurredAt.getTime())) {
        throw new TypeError("billing event occurredAt must be a valid instant");
      }
      const subscriptionResult = await this.applyPastDueSubscription(
        event,
        new Date(occurredAt.getTime() + this.pastDueGracePeriodMs).toISOString(),
      );
      if (!subscriptionResult.handled || subscriptionResult.action === "stale_subscription_event") {
        return subscriptionResult;
      }
    }
    const attemptId = event.metadata?.auto_recharge_attempt_id;
    if (attemptId != null && (typeof attemptId !== "string" || !uid)) {
      return { handled: false, error: "invalid_recharge_attempt" };
    }
    if (event.payment) {
      const matchedAttempt = await this.store.updateAutoRechargeAttemptByProviderPayment({
        provider: event.provider,
        providerPaymentId: event.payment.providerPaymentId,
        expectedAttemptId: typeof attemptId === "string" ? attemptId : undefined,
        expectedUserId: typeof attemptId === "string" ? uid : undefined,
        state: "failed",
        failureCode: "provider_payment_failed",
      });
      if (attemptId && !matchedAttempt) {
        return { handled: false, error: "recharge_payment_not_bound" };
      }
    } else if (attemptId) {
      return { handled: false, error: "recharge_payment_not_bound" };
    }
    if (event.subscription?.cyclePayment !== false) {
      await this.updateCheckoutIntentFromEvent(event, "failed");
    }
    return { handled: true, action: "payment_failed_recorded" };
  }

  async handleRefundCreated(event: BillingEvent): Promise<BillingEventResult> {
    if (!event.refund) return { handled: false, error: "no_refund_data" };
    const uid = await this.resolveAccountId(event);
    if (!uid) return { handled: false, error: "account_not_found" };
    if (uid) {
      const refundId = await this.store.upsertBillingRefund({
        provider: event.provider,
        providerRefundId: event.refund.providerRefundId,
        providerPaymentId: event.refund.providerPaymentId,
        userId: uid,
        amountMinor: event.refund.amountMinor,
        currency: event.refund.currency,
        reason: event.refund.reason,
        status: event.refund.status,
        providerUpdatedAt: event.occurredAt,
        metadata: event.metadata,
      });
      if (event.refund.status === "succeeded") {
        const payment = await this.store.getBillingPayment(
          event.provider,
          event.refund.providerPaymentId,
        );

        if (payment?.purpose === "credit_topup" && payment.id) {
          const grantId = await this.store.getBillingCreditGrantByPayment(String(payment.id));
          if (grantId) {
            const result = await this.store.postBillingRefund(
              refundId,
              grantId,
              event.refund.amountMinor,
              `billing:${event.eventId}:refund`,
            );
            if (!result.errorCode) return { handled: true, action: "refund_clawback" };
            if (
              result.errorCode !== "refund_not_succeeded" &&
              result.errorCode !== "refund_credit_rounds_to_zero"
            ) {
              return { handled: false, error: result.errorCode };
            }
          } else {
            return { handled: false, error: "refund_grant_not_found" };
          }
        }
      }
    }
    return { handled: true, action: "refund_recorded" };
  }

  async handleDisputeCreated(event: BillingEvent): Promise<BillingEventResult> {
    if (!event.dispute) return { handled: false, error: "no_dispute_data" };
    await this.store.upsertBillingDispute({
      provider: event.provider,
      providerDisputeId: event.dispute.providerDisputeId,
      providerPaymentId: event.dispute.providerPaymentId,
      status: event.dispute.status,
      reason: event.dispute.reason,
      metadata: event.metadata,
      providerUpdatedAt: event.occurredAt,
    });
    return { handled: true, action: "dispute_recorded" };
  }

  async handleDisputeClosed(event: BillingEvent): Promise<BillingEventResult> {
    if (!event.dispute) return { handled: false, error: "no_dispute_data" };
    await this.store.upsertBillingDispute({
      provider: event.provider,
      providerDisputeId: event.dispute.providerDisputeId,
      providerPaymentId: event.dispute.providerPaymentId,
      status: event.dispute.status,
      reason: event.dispute.reason,
      metadata: event.metadata,
      providerUpdatedAt: event.occurredAt,
    });
    return { handled: true, action: "dispute_closed" };
  }
}

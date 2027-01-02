import type Stripe from "stripe";
import { z } from "zod";
import type { BillingEventSink } from "../../bursar.js";
import type {
  BillingEvent,
  BillingCustomerInfo,
  BillingDisputeInfo,
  BillingPaymentInfo,
  BillingInvoiceInfo,
  BillingSubscriptionInfo,
} from "../../billing/types/index.js";
import { SUBSCRIPTION_STATUS } from "../../billing/types/subscriptions.js";
import {
  type NormalizedProviderLogger,
  type ProviderLogger,
  normalizeProviderLogger,
} from "../types.js";
import { persistedDiagnosticSummary } from "../../shared/diagnostics.js";
import {
  callBillingEventSink,
  requireCurrency,
  requireMinorUnits,
  requireProviderString,
} from "../_shared.js";

const STRIPE_SUBSCRIPTION_LIFECYCLE_EVENTS = {
  "customer.subscription.updated": "subscription.updated",
  "customer.subscription.deleted": "subscription.canceled",
  "customer.subscription.created": "subscription.created",
  "customer.subscription.paused": "subscription.paused",
  "customer.subscription.resumed": "subscription.resumed",
  "customer.subscription.trial_will_end": "subscription.trial_will_end",
} as const;

const billingSubscriptionStatusSchema = z.enum(SUBSCRIPTION_STATUS);
const identifier = z.string().min(1);
const expandable = z.object({ id: identifier });
const checkoutCustomerSchema = z.object({
  deleted: z.boolean().optional(),
  email: z.string().nullable().optional(),
});

function timestamp(value: number | null | undefined): string | null {
  return value == null ? null : new Date(value * 1000).toISOString();
}

function subscriptionInfo(subscription: Stripe.Subscription): BillingSubscriptionInfo {
  const item = subscription.items.data[0];
  const price = item?.price;
  const status = billingSubscriptionStatusSchema.safeParse(subscription.status);
  if (!status.success) {
    throw new Error(`Stripe returned an unsupported subscription status '${subscription.status}'`);
  }
  return {
    providerSubscriptionId: subscription.id,
    status: status.data,
    cancelAtPeriodEnd: subscription.cancel_at_period_end,
    periodStart: timestamp(item?.current_period_start),
    periodEnd: timestamp(item?.current_period_end),
    trialEnd: timestamp(subscription.trial_end),
    cancelAt: timestamp(subscription.cancel_at),
    endedAt: timestamp(subscription.ended_at),
    refs: price ? { priceId: price.id, productId: expandableId(price.product) } : undefined,
  };
}

export function expandableId(value: string | { id: string } | null | undefined): string | null {
  const stringValue = identifier.safeParse(value);
  if (stringValue.success) return stringValue.data;
  const objectValue = expandable.safeParse(value);
  return objectValue.success ? objectValue.data.id : null;
}

function checkoutCustomer(session: Stripe.Checkout.Session): BillingCustomerInfo | undefined {
  const customer = checkoutCustomerSchema.safeParse(session.customer);
  const providerCustomerId = expandableId(session.customer);
  let email = session.customer_details?.email ?? null;
  if (customer.success && customer.data.deleted !== true && customer.data.email != null) {
    email = customer.data.email;
  }
  return providerCustomerId || email ? { providerCustomerId, email } : undefined;
}

function checkoutPaymentInfo(
  session: Stripe.Checkout.Session,
  expandedSession: Stripe.Checkout.Session,
  status: "succeeded" | "failed",
): BillingPaymentInfo {
  if (expandedSession.line_items?.has_more || (expandedSession.line_items?.data.length ?? 0) > 1) {
    throw new TypeError("Stripe checkout must contain at most one line item");
  }
  if ((session.total_details?.amount_shipping ?? 0) !== 0) {
    throw new TypeError("Stripe checkout shipping charges are not supported");
  }
  const lineItem = expandedSession.line_items?.data[0];
  if (
    status === "succeeded" &&
    session.mode === "payment" &&
    ((session.total_details?.amount_discount ?? 0) !== 0 || (lineItem?.amount_discount ?? 0) !== 0)
  ) {
    throw new TypeError("Stripe checkout discounts are not supported for top-ups");
  }
  const price = lineItem?.price;
  if (
    status === "succeeded" &&
    session.mode === "payment" &&
    (!price || typeof price.id !== "string" || !price.id.trim())
  )
    throw new TypeError("Stripe successful top-up requires one expanded line item with a price ID");
  const paymentIntentId = expandableId(session.payment_intent);
  const taxMinor = requireMinorUnits(
    session.total_details?.amount_tax ?? 0,
    "Stripe checkout session.total_details.amount_tax",
  );
  const totalMinor = requireMinorUnits(
    session.amount_total,
    "Stripe checkout session.amount_total",
  );
  if (taxMinor > totalMinor)
    throw new TypeError("Stripe checkout tax must not exceed amount_total");

  return {
    providerPaymentId: requireProviderString(
      paymentIntentId ?? session.id,
      "Stripe checkout session payment identifier",
    ),
    // BillingPaymentInfo represents the pre-tax amount; tax is recorded separately.
    amountMinor: totalMinor - taxMinor,
    taxMinor,
    currency: requireCurrency(session.currency, "Stripe checkout session.currency"),
    purpose: session.mode === "subscription" ? "subscription" : "credit_topup",
    status,
    refs: price
      ? {
          productId: expandableId(price.product) ?? undefined,
          priceId: price.id,
        }
      : undefined,
  };
}

function invoicePaymentId(invoice: Stripe.Invoice): string | null {
  const payments = invoice.payments;
  if (!payments || payments.has_more || payments.data.length !== 1) return null;
  return expandableId(payments.data[0]?.payment.payment_intent);
}

function invoiceTaxMinor(invoice: Stripe.Invoice): number {
  return requireMinorUnits(
    invoice.total_taxes?.reduce(
      (total, item) => total + requireMinorUnits(item.amount, "Stripe invoice.total_taxes.amount"),
      0,
    ) ?? 0,
    "Stripe invoice.total_taxes",
  );
}

function invoiceCyclePayment(invoice: Stripe.Invoice): boolean | undefined {
  if (invoice.billing_reason === undefined) return undefined;
  return (
    invoice.billing_reason === "subscription_create" ||
    invoice.billing_reason === "subscription_cycle"
  );
}

function stripeDisputeStatus(status: Stripe.Dispute.Status): BillingDisputeInfo["status"] {
  switch (status) {
    case "needs_response":
    case "warning_needs_response":
      return "needs_response";
    case "under_review":
    case "warning_under_review":
      return "under_review";
    case "won":
    case "prevented":
      return "won";
    case "lost":
      return "lost";
    case "warning_closed":
      return "closed";
    default:
      throw new TypeError(`Unsupported Stripe dispute status: ${status}`);
  }
}

async function mapStripeEvent(
  event: Stripe.Event,
  occurredAt: string,
  stripe: Stripe,
  log: NormalizedProviderLogger,
): Promise<BillingEvent | undefined> {
  const base = { provider: "stripe", eventId: event.id, occurredAt };
  switch (event.type) {
    case "checkout.session.completed":
    case "checkout.session.async_payment_succeeded":
    case "checkout.session.async_payment_failed":
    case "checkout.session.expired": {
      const session = event.data.object;
      if (session.mode === "setup") return;
      if (event.type === "checkout.session.completed" && session.payment_status === "unpaid") {
        log.debug("Stripe Checkout completed with a delayed payment", { sessionId: session.id });
        return;
      }
      const metadata = session.metadata ?? {};
      const checkout = {
        ...base,
        accountId: session.client_reference_id ?? metadata.bursar_account_id,
        customer: checkoutCustomer(session),
        metadata,
      };
      if (event.type === "checkout.session.expired")
        return { ...checkout, eventType: "checkout.expired" };

      const failed = event.type === "checkout.session.async_payment_failed";
      if (session.mode !== "payment" && session.mode !== "subscription")
        throw new TypeError("Stripe checkout mode must be payment or subscription");
      const subscriptionId = expandableId(session.subscription)?.trim() || null;
      if (!failed && session.mode === "subscription" && !subscriptionId)
        throw new TypeError("Stripe successful subscription checkout requires a subscription ID");
      if (
        !failed &&
        session.payment_status !== "paid" &&
        !(session.mode === "subscription" && session.payment_status === "no_payment_required")
      )
        throw new TypeError("Stripe successful checkout has an inconsistent payment status");

      let subscription: BillingSubscriptionInfo | undefined;
      if (subscriptionId && (failed || session.mode === "subscription")) {
        subscription = subscriptionInfo(await stripe.subscriptions.retrieve(subscriptionId));
        if (!failed) return { ...checkout, eventType: "checkout.completed", subscription };
      }
      const expanded = await stripe.checkout.sessions.retrieve(session.id, {
        expand: ["line_items"],
      });
      const payment = checkoutPaymentInfo(session, expanded, failed ? "failed" : "succeeded");
      return failed
        ? { ...checkout, eventType: "payment.failed", subscription, payment }
        : { ...checkout, eventType: "payment.succeeded", payment };
    }

    case "customer.subscription.created":
    case "customer.subscription.paused":
    case "customer.subscription.resumed":
    case "customer.subscription.trial_will_end":
    case "customer.subscription.updated":
    case "customer.subscription.deleted": {
      const source = event.data.object;
      const subscription = subscriptionInfo(source);
      let eventType: BillingEvent["eventType"] = STRIPE_SUBSCRIPTION_LIFECYCLE_EVENTS[event.type];
      if (event.type === "customer.subscription.updated") {
        if (source.status === "canceled") eventType = "subscription.canceled";
        else if (source.cancel_at_period_end) eventType = "subscription.cancellation_scheduled";
      } else if (event.type === "customer.subscription.deleted") {
        subscription.status = "canceled";
        subscription.endedAt ??= occurredAt;
      }
      return {
        ...base,
        eventType,
        accountId: source.metadata?.bursar_account_id,
        customer: { providerCustomerId: expandableId(source.customer) },
        subscription,
        metadata: source.metadata,
      };
    }

    case "payment_intent.succeeded":
    case "payment_intent.payment_failed":
    case "payment_intent.canceled": {
      const intent = event.data.object;
      const metadata = intent.metadata ?? {};
      if (!metadata.auto_recharge_attempt_id) return;
      const succeeded = event.type === "payment_intent.succeeded";
      const canceled = event.type === "payment_intent.canceled";
      const payment: BillingPaymentInfo = {
        providerPaymentId: intent.id,
        amountMinor: requireMinorUnits(intent.amount, "Stripe payment intent.amount"),
        taxMinor: 0,
        currency: requireCurrency(intent.currency, "Stripe payment intent.currency"),
        purpose: "credit_topup",
        status: succeeded ? "succeeded" : canceled ? "canceled" : "failed",
        refs: {
          productId: metadata.product_id,
          priceId: metadata.price_id,
        },
      };
      return {
        ...base,
        eventType: succeeded ? "payment.succeeded" : "payment.failed",
        accountId: metadata.bursar_account_id,
        payment,
        metadata,
      };
    }

    case "charge.dispute.created":
    case "charge.dispute.updated":
    case "charge.dispute.closed": {
      const dispute = event.data.object;
      const providerPaymentId =
        expandableId(dispute.payment_intent) ?? expandableId(dispute.charge);
      return {
        ...base,
        eventType: event.type === "charge.dispute.closed" ? "dispute.closed" : "dispute.created",
        accountId: dispute.metadata?.bursar_account_id,
        dispute: {
          providerDisputeId: dispute.id,
          providerPaymentId: requireProviderString(
            providerPaymentId,
            "Stripe dispute payment identifier",
          ),
          status: stripeDisputeStatus(dispute.status),
          reason: dispute.reason,
        },
        metadata: dispute.metadata,
      };
    }

    case "invoice.paid":
    case "invoice.payment_failed": {
      const invoice = event.data.object;
      const details = invoice.parent?.subscription_details;
      const subscriptionId = expandableId(details?.subscription);
      if (!subscriptionId) {
        log.debug(`${event.type}: no subscription reference`, { invoiceId: invoice.id });
        return;
      }
      const source = await stripe.subscriptions.retrieve(subscriptionId);
      const metadata = { ...source.metadata, ...details?.metadata, ...invoice.metadata };
      const subscription = subscriptionInfo(source);
      const cyclePayment = invoiceCyclePayment(invoice);
      if (cyclePayment !== undefined) subscription.cyclePayment = cyclePayment;

      const paid = event.type === "invoice.paid";
      const info: BillingInvoiceInfo = {
        providerInvoiceId: invoice.id,
        status: paid ? "paid" : "open",
        amountPaidMinor: requireMinorUnits(invoice.amount_paid, "Stripe invoice.amount_paid"),
        amountDueMinor: requireMinorUnits(invoice.amount_due, "Stripe invoice.amount_due"),
        currency: requireCurrency(invoice.currency, "Stripe invoice.currency"),
      };
      const result: BillingEvent = {
        ...base,
        eventType: event.type,
        accountId: metadata.bursar_account_id ?? source.metadata?.bursar_account_id,
        customer: { providerCustomerId: expandableId(invoice.customer) },
        subscription,
        invoice: info,
        metadata,
      };
      if (paid) {
        subscription.periodStart ??= timestamp(invoice.period_start);
        subscription.periodEnd ??= timestamp(invoice.period_end);
        info.periodStart = subscription.periodStart;
        info.periodEnd = subscription.periodEnd;
      } else {
        const paymentId = invoicePaymentId(invoice);
        if (paymentId) {
          result.eventType = "payment.failed";
          result.payment = {
            providerPaymentId: paymentId,
            amountMinor: requireMinorUnits(invoice.subtotal, "Stripe invoice.subtotal"),
            taxMinor: invoiceTaxMinor(invoice),
            currency: info.currency,
            purpose: "subscription",
            status: "failed",
            refs: subscription.refs,
          };
        }
      }
      return result;
    }

    case "refund.created":
    case "refund.updated":
    case "refund.failed": {
      const refund = event.data.object;
      const status =
        refund.status === "succeeded" || refund.status === "failed" || refund.status === "canceled"
          ? refund.status
          : "pending";
      const providerPaymentId = expandableId(refund.payment_intent);
      return {
        ...base,
        eventType: event.type,
        accountId: refund.metadata?.bursar_account_id,
        refund: {
          providerRefundId: refund.id,
          providerPaymentId: requireProviderString(
            providerPaymentId,
            "Stripe refund.payment_intent",
          ),
          amountMinor: requireMinorUnits(refund.amount, "Stripe refund.amount", true),
          currency: requireCurrency(refund.currency, "Stripe refund.currency"),
          reason: refund.reason,
          status,
        },
        metadata: refund.metadata,
      };
    }

    default:
      log.debug("Unhandled Stripe webhook event", {
        eventType: event.type,
        eventId: event.id,
      });
  }
}

export async function handleStripeWebhook(
  event: Stripe.Event,
  sink: BillingEventSink,
  stripe: Stripe,
  logger?: ProviderLogger | null,
): Promise<{ received: boolean }> {
  const log = normalizeProviderLogger(logger);
  if (!Number.isSafeInteger(event.created) || event.created < 0) {
    throw new TypeError("Stripe event.created must be a non-negative Unix timestamp");
  }
  const occurredAt = new Date(event.created * 1000).toISOString();
  try {
    const mapped = await mapStripeEvent(event, occurredAt, stripe, log);
    if (mapped) await callBillingEventSink(sink, mapped);
  } catch (err) {
    log.error("Stripe webhook processing failed", {
      eventId: event.id,
      eventType: event.type,
      err: persistedDiagnosticSummary(err, "webhook_processing_failed"),
    });
    throw err;
  }

  return { received: true };
}

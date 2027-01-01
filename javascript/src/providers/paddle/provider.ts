import {
  ApiError,
  type Paddle,
  type SubscriptionPreview,
  type UpdateSubscriptionRequestBody,
} from "@paddle/paddle-node-sdk";
import { z } from "zod";

import type { BillingEventSink } from "../../bursar.js";
import { ProviderCapabilityNotSupportedError, ProviderResponseError } from "../../errors.js";
import { requireStableKey } from "../../shared/idempotency.js";
import {
  deduplicatePaymentMethods,
  normalizeProviderLogger,
  type ChangePlanParams,
  type ChangePlanPreview,
  type CheckoutParams,
  type CheckoutSessionResult,
  type CheckoutSessionStatus,
  type CreateCustomerParams,
  type PaymentMethodInfo,
  type PaymentProvider,
  type PortalParams,
  type SubscriptionPortalParams,
  type PreviewChangePlanParams,
  type ProviderInvoiceReference,
  type ProviderLogger,
  type UpdatePaymentMethodParams,
  type WebhookRequest,
  type WebhookResult,
} from "../types.js";
import { handlePaddleWebhook } from "./event-mapper.js";

export interface PaddleProviderOptions {
  getClient: () => Paddle;
  webhookSecret: string;
  eventSink: BillingEventSink;
  logger?: ProviderLogger | null;
  /** Approved Paddle.js payment page. Omit to use the default payment link. */
  checkoutUrl?: string;
}

const text = z.string().trim().min(1);
const url = z.url({ protocol: /^https$/u }).refine((value) => {
  const parsed = new URL(value);
  return !parsed.username && !parsed.password;
});
const paddleCustomer = z.string().regex(/^ctm_[a-z0-9]+$/u);
const paddleTransaction = z.string().regex(/^txn_[a-z0-9]+$/u);
const paddleSubscription = z.string().regex(/^sub_[a-z0-9]+$/u);
const paddlePrice = z.string().regex(/^pri_[a-z0-9]+$/u);
const quantity = z.int().positive();
const amount = z.string().regex(/^\d+$/u).transform(Number).pipe(z.int().nonnegative());
const currency = z.string().regex(/^[A-Z]{3}$/u);
const instant = z.iso.datetime({ offset: true });

function checked<T>(
  operation: string,
  field: string,
  schema: z.ZodType<T>,
  value: z.input<typeof schema>,
): T {
  const parsed = schema.safeParse(value);
  if (!parsed.success) {
    throw new ProviderResponseError("paddle", operation, { details: { field } });
  }
  return parsed.data;
}

// The SDK accepts one digest per call. Paddle may include several during key rotation.
function signatureCandidates(header: string): string[] {
  let timestamp: string | undefined;
  const digests: string[] = [];
  for (const field of header.split(";")) {
    const part = field.trim();
    if (/^ts=[1-9]\d*$/u.test(part) && !timestamp) {
      timestamp = part;
    } else if (/^h1=[a-f0-9]{64}$/u.test(part)) {
      digests.push(part);
    } else {
      return [];
    }
  }
  return timestamp ? digests.map((digest) => `${timestamp};${digest}`) : [];
}

function checkoutStatus(status: string): CheckoutSessionStatus {
  switch (status) {
    case "completed":
      return { paymentStatus: "succeeded" };
    case "paid":
      return { paymentStatus: "processing" };
    case "canceled":
      return { paymentStatus: "cancelled" };
    case "past_due":
      return { paymentStatus: "failed" };
    case "draft":
    case "ready":
    case "billed":
      return { paymentStatus: "requires_customer_action" };
    default:
      throw new ProviderResponseError("paddle", "getCheckoutSessionStatus", {
        details: { field: "status" },
      });
  }
}

async function planUpdate(
  client: Paddle,
  params: PreviewChangePlanParams,
  metadata?: Record<string, string>,
): Promise<UpdateSubscriptionRequestBody> {
  // Deferring payment until renewal in Paddle still changes the items immediately.
  if (params.effectiveAt === "next_billing_date") {
    throw new ProviderCapabilityNotSupportedError("paddle", "requested plan change policy");
  }
  const subscription = await client.subscriptions.get(
    paddleSubscription.parse(params.providerSubscriptionId),
  );
  checked("changePlan", "id", z.literal(params.providerSubscriptionId), subscription.id);
  if (
    subscription.items.length !== 1 ||
    !subscription.items[0]?.recurring ||
    subscription.items[0].quantity !== 1 ||
    (params.quantity ?? 1) !== 1
  ) {
    throw new ProviderCapabilityNotSupportedError("paddle", "multi-item subscription changes");
  }
  return {
    items: [{ priceId: paddlePrice.parse(params.productId), quantity: 1 }],
    customData: metadata ? { ...subscription.customData, ...metadata } : undefined,
    prorationBillingMode:
      params.prorationBillingMode === "prorated_immediately_keep_cycle"
        ? "prorated_immediately"
        : params.prorationBillingMode,
  };
}

function planPreview(preview: SubscriptionPreview): ChangePlanPreview {
  const op = "previewChangePlan";
  const immediate = preview.immediateTransaction;
  const totals = immediate?.details.totals;
  const recurring = preview.recurringTransactionDetails?.totals;
  const code = checked(op, "currency_code", currency, preview.currencyCode);
  if (!recurring || recurring.currencyCode !== code || (totals && totals.currencyCode !== code))
    throw new ProviderResponseError("paddle", op, { details: { field: "currency_code" } });
  const result: ChangePlanPreview = {
    recurringAmount: checked(op, "recurring.total", amount, recurring.total),
    recurringCurrency: code,
    totalAmount: totals ? checked(op, "total", amount, totals.total) : 0,
    settlementAmount: totals ? checked(op, "grand_total", amount, totals.grandTotal) : 0,
    taxAmount: totals ? checked(op, "grand_total_tax", amount, totals.grandTotalTax) : 0,
    customerCredits: totals ? checked(op, "credit", amount, totals.credit) : 0,
    currency: code,
    effectiveAt: immediate
      ? checked(op, "billing_period.starts_at", instant, immediate.billingPeriod.startsAt)
      : new Date().toISOString(),
    lineItems: (immediate?.details.lineItems ?? []).map((item) => ({
      productId: checked(op, "price_id", paddlePrice, item.priceId),
      name: checked(op, "product.name", text, item.product.name),
      quantity: checked(op, "quantity", quantity, item.quantity),
      unitPrice: checked(op, "unit_totals.subtotal", amount, item.unitTotals.subtotal),
      subtotal: checked(op, "totals.subtotal", amount, item.totals.subtotal),
      tax: checked(op, "totals.tax", amount, item.totals.tax),
      currency: code,
      prorationFactor: item.proration
        ? checked(
            op,
            "proration.rate",
            z
              .string()
              .regex(/^\d+(?:\.\d+)?$/u)
              .transform(Number)
              .pipe(z.number().min(0).max(1)),
            item.proration.rate,
          )
        : 1,
    })),
  };
  if ((result.taxAmount ?? 0) > result.settlementAmount)
    throw new ProviderResponseError("paddle", op, { details: { field: "grand_total_tax" } });
  if (preview.nextBilledAt) {
    result.nextBillingDate = checked(op, "next_billed_at", instant, preview.nextBilledAt);
  }
  return result;
}

/** Paddle Billing adapter. Use Bursar commerce to durably serialize checkout dispatch. */
export class PaddleProvider implements PaymentProvider {
  readonly provider = "paddle" as const;
  private readonly getClient: () => Paddle;
  private readonly webhookSecret: string;
  private readonly eventSink: BillingEventSink;
  private readonly logger: ReturnType<typeof normalizeProviderLogger>;
  private readonly checkoutUrl?: string;

  constructor(options: PaddleProviderOptions) {
    if (!options.webhookSecret.trim()) throw new TypeError("webhookSecret must not be empty");
    this.getClient = options.getClient;
    this.webhookSecret = options.webhookSecret;
    this.eventSink = options.eventSink;
    this.logger = normalizeProviderLogger(options.logger);
    if (options.checkoutUrl !== undefined) this.checkoutUrl = url.parse(options.checkoutUrl);
  }

  async createCheckoutSession(params: CheckoutParams): Promise<CheckoutSessionResult> {
    requireStableKey(params.idempotencyKey);
    const count = quantity.parse(params.quantity ?? 1);
    const client = this.getClient();
    text.parse(params.accountId);
    text.parse(params.returnUrl);
    text.parse(params.cancelUrl);
    if (params.customerId !== undefined) paddleCustomer.parse(params.customerId);
    if (params.type === "subscription" && count !== 1)
      throw new TypeError("Paddle subscriptions require a quantity of one");
    const priceId = paddlePrice.parse(params.productId);
    const price = await client.prices.get(priceId);
    const trial = params.trial;
    // Paddle trials are defined on the price; the transaction cannot override them.
    if (
      price.id !== priceId ||
      price.status !== "active" ||
      Boolean(price.billingCycle) !== (params.type === "subscription") ||
      (trial &&
        (params.type !== "subscription" ||
          !["day", "week"].includes(trial.unit) ||
          !Number.isSafeInteger(trial.count) ||
          trial.count <= 0)) ||
      trial?.unit !== price.trialPeriod?.interval ||
      trial?.count !== price.trialPeriod?.frequency ||
      price.trialPeriod?.unitPrice != null ||
      price.trialPeriod?.unitPriceOverrides.length
    ) {
      throw new TypeError("Paddle price must be active and match the checkout kind and trial");
    }
    const transaction = await client.transactions.create({
      items: [{ priceId, quantity: count }],
      collectionMode: "automatic",
      customerId: params.customerId,
      customData: { ...params.metadata, bursar_account_id: params.accountId },
      checkout: this.checkoutUrl ? { url: this.checkoutUrl } : undefined,
    });
    if (transaction.customerId && transaction.customerId !== params.customerId)
      throw new ProviderResponseError("paddle", "createCheckoutSession", {
        details: { field: "customer_id" },
      });
    return {
      url: checked("createCheckoutSession", "checkout.url", url, transaction.checkout?.url),
      customerId: params.customerId,
      providerSessionId: checked("createCheckoutSession", "id", paddleTransaction, transaction.id),
    };
  }

  async getCheckoutSessionStatus(providerSessionId: string): Promise<CheckoutSessionStatus | null> {
    try {
      const transaction = await this.getClient().transactions.get(
        paddleTransaction.parse(providerSessionId),
      );
      checked("getCheckoutSessionStatus", "id", z.literal(providerSessionId), transaction.id);
      return checkoutStatus(transaction.status);
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) return null;
      throw error;
    }
  }

  async createCustomer(params: CreateCustomerParams) {
    requireStableKey(params.idempotencyKey);
    const customer = await this.getClient().customers.create({
      email: text.parse(params.email),
      name: params.name.trim() || undefined,
      customData: params.metadata,
    });
    return { customerId: checked("createCustomer", "id", paddleCustomer, customer.id) };
  }

  async createCustomerPortalSession(params: PortalParams) {
    const session = await this.getClient().customerPortalSessions.create(
      paddleCustomer.parse(params.customerId),
    );
    checked(
      "createCustomerPortalSession",
      "customer_id",
      z.literal(params.customerId),
      session.customerId,
    );
    return {
      url: checked(
        "createCustomerPortalSession",
        "urls.general.overview",
        url,
        session.urls.general.overview,
      ),
    };
  }

  async createUpdatePaymentMethodSession(params: UpdatePaymentMethodParams) {
    const session = await this.getClient().customerPortalSessions.create(
      paddleCustomer.parse(params.customerId),
      [paddleSubscription.parse(params.subscriptionId)],
    );
    checked(
      "createUpdatePaymentMethodSession",
      "customer_id",
      z.literal(params.customerId),
      session.customerId,
    );
    const subscription = session.urls.subscriptions.find(
      (item) => item.id === params.subscriptionId,
    );
    return {
      url: checked(
        "createUpdatePaymentMethodSession",
        "update_subscription_payment_method",
        url,
        subscription?.updateSubscriptionPaymentMethod,
      ),
    };
  }

  async createSubscriptionPortalSession(params: SubscriptionPortalParams) {
    const session = await this.getClient().customerPortalSessions.create(
      paddleCustomer.parse(params.customerId),
      [paddleSubscription.parse(params.subscriptionId)],
    );
    checked(
      "createSubscriptionPortalSession",
      "customer_id",
      z.literal(params.customerId),
      session.customerId,
    );
    const subscription = session.urls.subscriptions.find(
      (item) => item.id === params.subscriptionId,
    );
    return {
      url: checked(
        "createSubscriptionPortalSession",
        "view_subscription",
        url,
        subscription?.viewSubscription,
      ),
    };
  }

  async listPaymentMethods(customerId: string): Promise<PaymentMethodInfo[]> {
    const cards: PaymentMethodInfo[] = [];
    for await (const method of this.getClient().paymentMethods.list(
      paddleCustomer.parse(customerId),
    )) {
      const op = "listPaymentMethods";
      checked(op, "customer_id", z.literal(customerId), method.customerId);
      if (method.type !== "card") continue;
      cards.push({
        id: checked(op, "id", z.string().regex(/^paymtd_[a-z0-9]+$/u), method.id),
        brand: checked(op, "card.type", text, method.card?.type),
        last4: checked(op, "card.last4", z.string().regex(/^\d{4}$/u), method.card?.last4),
        expiryMonth: checked(
          op,
          "card.expiry_month",
          z.int().min(1).max(12),
          method.card?.expiryMonth,
        ),
        expiryYear: checked(op, "card.expiry_year", z.int().min(1000), method.card?.expiryYear),
      });
    }
    return deduplicatePaymentMethods(cards);
  }

  async getInvoiceUrl(document: ProviderInvoiceReference) {
    const id = document.providerInvoiceId ?? document.providerPaymentId;
    if (!id) return null;
    if (document.providerPaymentId && document.providerPaymentId !== id)
      throw new TypeError("Conflicting Paddle transaction IDs");
    const pdf = await this.getClient().transactions.getInvoicePDF(paddleTransaction.parse(id));
    return { url: checked("getInvoiceUrl", "url", url, pdf.url) };
  }

  async cancelSubscription(subscriptionId: string, idempotencyKey: string): Promise<void> {
    requireStableKey(idempotencyKey);
    const client = this.getClient();
    const subscription = await client.subscriptions.get(paddleSubscription.parse(subscriptionId));
    checked("getSubscription", "id", z.literal(subscriptionId), subscription.id);
    if (subscription.scheduledChange?.action === "cancel" || subscription.status === "canceled")
      return;
    if (subscription.scheduledChange || subscription.status === "paused")
      throw new ProviderCapabilityNotSupportedError("paddle", "cancel at next billing period");
    const result = await client.subscriptions.cancel(subscriptionId, {
      effectiveFrom: "next_billing_period",
    });
    if (result.id !== subscriptionId || result.scheduledChange?.action !== "cancel")
      throw new ProviderResponseError("paddle", "cancelSubscription");
  }

  async reactivateSubscription(subscriptionId: string, idempotencyKey: string): Promise<void> {
    requireStableKey(idempotencyKey);
    const client = this.getClient();
    const subscription = await client.subscriptions.get(paddleSubscription.parse(subscriptionId));
    checked("getSubscription", "id", z.literal(subscriptionId), subscription.id);
    if (subscription.status === "canceled" || subscription.status === "paused")
      throw new ProviderCapabilityNotSupportedError("paddle", "reactivate inactive subscription");
    if (!subscription.scheduledChange) return;
    if (subscription.scheduledChange.action !== "cancel")
      throw new ProviderCapabilityNotSupportedError("paddle", "clear unrelated scheduled change");
    const result = await client.subscriptions.update(subscriptionId, { scheduledChange: null });
    if (result.id !== subscriptionId || result.scheduledChange)
      throw new ProviderResponseError("paddle", "reactivateSubscription");
  }

  async changePlan(params: ChangePlanParams): Promise<void> {
    requireStableKey(params.idempotencyKey);
    const client = this.getClient();
    const body = await planUpdate(client, params, params.metadata);
    body.onPaymentFailure = params.onPaymentFailure ?? "prevent_change";
    const result = await client.subscriptions.update(params.providerSubscriptionId, body);
    if (
      result.id !== params.providerSubscriptionId ||
      result.items.length !== 1 ||
      result.items[0]?.price.id !== params.productId ||
      result.items[0].quantity !== 1
    )
      throw new ProviderResponseError("paddle", "changePlan");
  }

  async previewChangePlan(params: PreviewChangePlanParams): Promise<ChangePlanPreview> {
    const client = this.getClient();
    const body = await planUpdate(client, params);
    return planPreview(
      await client.subscriptions.previewUpdate(params.providerSubscriptionId, body),
    );
  }

  async handleWebhook(req: WebhookRequest): Promise<WebhookResult> {
    const headers = Object.entries(req.headers).filter(
      ([name]) => name.toLowerCase() === "paddle-signature",
    );
    const signature = headers.length === 1 ? headers[0]?.[1] : undefined;
    const webhooks = this.getClient().webhooks;
    let valid = false;
    for (const candidate of signatureCandidates(signature ?? "")) {
      try {
        valid = await webhooks.isSignatureValid(req.rawBody, this.webhookSecret, candidate);
        if (valid) break;
      } catch {
        // The official SDK throws on malformed headers and returns false on a mismatch.
        break;
      }
    }
    if (!valid) {
      this.logger.warn("[PaddleProvider] webhook verification failed");
      return {
        received: false,
        retryable: false,
        provider: this.provider,
        eventId: null,
        eventType: null,
      };
    }
    return handlePaddleWebhook(req.rawBody, this.eventSink);
  }
}

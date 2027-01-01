import Stripe from "stripe";
import { z } from "zod";
import type { CheckoutPaymentStatus, PaymentProvider } from "../types.js";
import {
  deduplicatePaymentMethods,
  ProviderOperationOutcomeUnknownError,
  SavedPaymentChargeRejectedError,
  type ProviderLogger,
  normalizeProviderLogger,
} from "../types.js";
import type {
  CheckoutParams,
  CheckoutSessionResult,
  PortalParams,
  UpdatePaymentMethodParams,
  PaymentMethodSetupParams,
  CreateCustomerParams,
  PaymentMethodInfo,
  WebhookRequest,
  ChangePlanParams,
  PreviewChangePlanParams,
  ChangePlanPreview,
  SavedPaymentChargeParams,
  SavedPaymentChargeResult,
  SavedPaymentChargeQuote,
  WebhookResult,
} from "../types.js";
import type { BillingEventSink } from "../../bursar.js";
import { ProviderResponseError } from "../../errors.js";
import { requireStableKey, scopedStableKey } from "../../shared/idempotency.js";
import { isDefinitiveProviderRejection } from "../../shared/provider-rejection.js";
import { expandableId, handleStripeWebhook } from "./event-mapper.js";

function requireStripeText(
  value: string | null | undefined,
  operation: string,
  field: string,
): string {
  const parsed = z.string().trim().min(1).safeParse(value);
  if (!parsed.success) {
    throw new ProviderResponseError("stripe", operation, {
      details: { field },
    });
  }
  return parsed.data;
}

function requireStripeInteger(
  value: number | null | undefined,
  operation: string,
  field: string,
  minimum = 0,
): number {
  const parsed = z.number().safeParse(value);
  if (!parsed.success || !Number.isSafeInteger(parsed.data) || parsed.data < minimum) {
    throw new ProviderResponseError("stripe", operation, {
      details: { field },
    });
  }
  return parsed.data;
}

function requireStripeNumber(
  value: number | string | Stripe.Decimal | null | undefined,
  operation: string,
  field: string,
): number {
  const scalar = z.union([z.number(), z.string().regex(/^-?\d+(?:\.\d+)?$/u)]).safeParse(value);
  const decimal = z
    .custom<Stripe.Decimal>(
      (candidate) => z.object({ toString: z.function() }).safeParse(candidate).success,
    )
    .safeParse(value);
  let parsed = Number.NaN;
  try {
    if (scalar.success) parsed = Number(scalar.data);
    else if (decimal.success) parsed = Number(decimal.data.toString());
  } catch {
    // Provider validation below converts hostile value coercion into a stable SDK error.
  }
  if (!Number.isFinite(parsed)) {
    throw new ProviderResponseError("stripe", operation, {
      details: { field },
    });
  }
  return parsed;
}

const paymentIntentSchema = z.object({
  status: z.enum([
    "succeeded",
    "processing",
    "requires_action",
    "requires_payment_method",
    "requires_confirmation",
    "requires_capture",
    "canceled",
  ] satisfies Stripe.PaymentIntent.Status[]),
});

function paymentIntentStatus(intent: Stripe.PaymentIntent | string | null): CheckoutPaymentStatus {
  const status = paymentIntentSchema.safeParse(intent).data?.status;
  if (status === "requires_action") return "requires_customer_action";
  if (status === "canceled") return "cancelled";
  return status ?? null;
}

function scheduleOptions(
  key: string,
  action: "create" | "update" | "release",
): Stripe.RequestOptions {
  return { idempotencyKey: scopedStableKey(key, `schedule-${action}`), maxNetworkRetries: 1 };
}

function subscriptionItem(
  subscription: Stripe.Subscription,
  operation: string,
): Stripe.SubscriptionItem {
  const { data, has_more } = subscription.items;
  const item = data[0];
  if (!item || data.length !== 1 || has_more) {
    throw new ProviderResponseError("stripe", operation, {
      details: { field: "subscription.items" },
    });
  }
  requireStripeText(item.id, operation, "subscription.items.id");
  return item;
}

function schedulePhaseParams(
  phase: Stripe.SubscriptionSchedule.Phase,
): Stripe.SubscriptionScheduleUpdateParams.Phase {
  const items = phase.items.map((item) => {
    const itemParams: Stripe.SubscriptionScheduleUpdateParams.Phase["items"][number] = {
      price: requireStripeText(
        expandableId(item.price),
        "changePlan",
        "schedule.phases.items.price",
      ),
      quantity: item.quantity,
    };
    if (item.metadata) itemParams.metadata = item.metadata;
    if (item.tax_rates) {
      itemParams.tax_rates = item.tax_rates.map((taxRate) =>
        requireStripeText(expandableId(taxRate), "changePlan", "schedule.phases.items.tax_rates"),
      );
    }
    return itemParams;
  });
  if (items.length === 0) {
    throw new ProviderResponseError("stripe", "changePlan", {
      details: { field: "schedule.phases.items" },
    });
  }
  const result: Stripe.SubscriptionScheduleUpdateParams.Phase = {
    items,
    start_date: phase.start_date,
    end_date: phase.end_date,
  };
  if (phase.automatic_tax) result.automatic_tax = { enabled: phase.automatic_tax.enabled };
  if (phase.billing_cycle_anchor) result.billing_cycle_anchor = phase.billing_cycle_anchor;
  if (phase.collection_method) result.collection_method = phase.collection_method;
  if (phase.currency) result.currency = phase.currency;
  const defaultPaymentMethod = expandableId(phase.default_payment_method);
  if (defaultPaymentMethod) result.default_payment_method = defaultPaymentMethod;
  if (phase.description != null) result.description = phase.description;
  if (phase.metadata) result.metadata = phase.metadata;
  if (phase.proration_behavior) result.proration_behavior = phase.proration_behavior;
  if (phase.trial_end != null) result.trial_end = phase.trial_end;
  return result;
}

function stripeProrationBehavior(
  mode: ChangePlanParams["prorationBillingMode"],
): Stripe.SubscriptionUpdateParams.ProrationBehavior {
  return mode === "do_not_bill" ? "none" : "always_invoice";
}

export interface StripeProviderOptions {
  getClient: () => Stripe;
  webhookSecret: string;
  eventSink: BillingEventSink;
  logger?: ProviderLogger | null;
}

export class StripeProvider implements PaymentProvider {
  readonly provider = "stripe" as const;
  private readonly getStripe: () => Stripe;
  private readonly sink: BillingEventSink;
  private readonly webhookSecret: string;
  private readonly logger: ReturnType<typeof normalizeProviderLogger>;

  constructor(options: StripeProviderOptions) {
    if (!options.webhookSecret.trim()) throw new TypeError("webhookSecret must not be empty");
    this.getStripe = options.getClient;
    this.sink = options.eventSink;
    this.webhookSecret = options.webhookSecret;
    this.logger = normalizeProviderLogger(options.logger);
  }

  async createCheckoutSession(params: CheckoutParams): Promise<CheckoutSessionResult> {
    const idempotencyKey = requireStableKey(params.idempotencyKey);
    this.logger.info("[StripeProvider] createCheckoutSession", {
      productId: params.productId,
      type: params.type,
      hasAccountId: Boolean(params.accountId),
    });
    if (!params.accountId) throw new TypeError("Financial account is required for checkout");
    const trial = params.trial;
    if (trial && (params.type !== "subscription" || !["day", "week"].includes(trial.unit))) {
      throw new TypeError("Stripe checkout trials require a subscription and day or week units");
    }
    const trialDays = trial ? trial.count * (trial.unit === "week" ? 7 : 1) : undefined;
    if (
      trialDays !== undefined &&
      (!Number.isSafeInteger(trialDays) || trialDays < 1 || trialDays > 730)
    ) {
      throw new TypeError("Stripe checkout trial must be between 1 and 730 days");
    }
    const stripe = this.getStripe();

    let customerId = params.customerId;
    if (!customerId) {
      const customerParams: Stripe.CustomerCreateParams = {
        metadata: { bursar_account_id: params.accountId },
      };
      if (params.email) customerParams.email = params.email;
      const customer = await stripe.customers.create(customerParams, {
        idempotencyKey: scopedStableKey(idempotencyKey, "customer"),
      });
      customerId = customer.id;
    }

    const sessionOpts: Stripe.Checkout.SessionCreateParams = {
      customer: customerId,
      mode: params.type === "subscription" ? "subscription" : "payment",
      line_items: [{ price: params.productId, quantity: params.quantity ?? 1 }],
      success_url: params.returnUrl,
      cancel_url: params.cancelUrl,
      client_reference_id: params.accountId,
      automatic_tax: { enabled: true },
      metadata: { ...params.metadata, bursar_account_id: params.accountId },
      ...(params.type === "subscription"
        ? {
            subscription_data: {
              metadata: {
                ...params.metadata,
                bursar_account_id: params.accountId,
              },
            },
          }
        : {
            payment_intent_data: {
              metadata: {
                ...params.metadata,
                bursar_account_id: params.accountId,
              },
            },
          }),
    };
    if (trialDays !== undefined && sessionOpts.subscription_data)
      sessionOpts.subscription_data.trial_period_days = trialDays;
    const session = await stripe.checkout.sessions.create(sessionOpts, { idempotencyKey });

    return {
      url: requireStripeText(session.url, "createCheckoutSession", "url"),
      customerId: requireStripeText(customerId, "createCheckoutSession", "customer"),
      providerSessionId: requireStripeText(session.id, "createCheckoutSession", "id"),
    };
  }

  async getCheckoutSessionStatus(providerSessionId: string): Promise<{
    paymentStatus: CheckoutPaymentStatus;
  } | null> {
    let session: Stripe.Checkout.Session;
    try {
      session = await this.getStripe().checkout.sessions.retrieve(providerSessionId, {
        expand: ["payment_intent"],
      });
    } catch (error) {
      if (
        error instanceof Stripe.errors.StripeInvalidRequestError &&
        error.code === "resource_missing"
      ) {
        return null;
      }
      throw error;
    }
    if (session.status === "expired") return { paymentStatus: "cancelled" };
    if (session.payment_status === "paid" || session.payment_status === "no_payment_required") {
      return { paymentStatus: "succeeded" };
    }
    if (session.status === "open") return { paymentStatus: "processing" };
    return { paymentStatus: paymentIntentStatus(session.payment_intent) };
  }

  async createCustomerPortalSession(params: PortalParams): Promise<{ url: string }> {
    const stripe = this.getStripe();
    const session = await stripe.billingPortal.sessions.create({
      customer: params.customerId,
      return_url: params.returnUrl,
    });
    return {
      url: requireStripeText(session.url, "createCustomerPortalSession", "url"),
    };
  }

  async createUpdatePaymentMethodSession(
    params: UpdatePaymentMethodParams,
  ): Promise<{ url: string }> {
    const stripe = this.getStripe();
    const session = await stripe.billingPortal.sessions.create({
      customer: params.customerId,
      return_url: params.returnUrl,
      flow_data: { type: "payment_method_update" },
    });
    return {
      url: requireStripeText(session.url, "createUpdatePaymentMethodSession", "url"),
    };
  }

  async createPaymentMethodSetupSession(
    params: PaymentMethodSetupParams,
  ): Promise<{ url: string }> {
    const stripe = this.getStripe();
    const session = await stripe.checkout.sessions.create({
      customer: params.customerId,
      mode: "setup",
      success_url: params.returnUrl,
      cancel_url: params.cancelUrl ?? params.returnUrl,
      allowed_payment_method_types: ["card"],
    });
    return {
      url: requireStripeText(session.url, "createPaymentMethodSetupSession", "url"),
    };
  }

  async handleWebhook(req: WebhookRequest): Promise<WebhookResult> {
    const stripe = this.getStripe();
    const signature = req.headers["stripe-signature"];
    if (!signature) {
      return {
        received: false,
        retryable: false,
        provider: this.provider,
        eventId: null,
        eventType: null,
      };
    }

    let event: Stripe.Event;
    try {
      event = stripe.webhooks.constructEvent(req.rawBody, signature, this.webhookSecret);
    } catch (err) {
      if (err instanceof Stripe.errors.StripeSignatureVerificationError) {
        return {
          received: false,
          retryable: false,
          provider: this.provider,
          eventId: null,
          eventType: null,
        };
      }
      throw err;
    }

    const result = await handleStripeWebhook(event, this.sink, stripe, this.logger);
    return {
      received: result.received,
      retryable: false,
      provider: this.provider,
      eventId: event.id,
      eventType: event.type,
    };
  }

  async cancelSubscription(subscriptionId: string, idempotencyKey: string): Promise<void> {
    const stableKey = requireStableKey(idempotencyKey);
    const stripe = this.getStripe();
    await stripe.subscriptions.update(
      subscriptionId,
      { cancel_at_period_end: true },
      { idempotencyKey: stableKey },
    );
  }

  async reactivateSubscription(subscriptionId: string, idempotencyKey: string): Promise<void> {
    const stableKey = requireStableKey(idempotencyKey);
    const stripe = this.getStripe();
    await stripe.subscriptions.update(
      subscriptionId,
      { cancel_at_period_end: false },
      { idempotencyKey: stableKey },
    );
  }

  async cancelScheduledPlanChange(
    _subscriptionId: string,
    providerOperationId: string | null | undefined,
    idempotencyKey: string,
  ): Promise<void> {
    const stableKey = requireStableKey(idempotencyKey);
    if (!providerOperationId) throw new TypeError("Stripe scheduled change has no schedule ID");
    await this.getStripe().subscriptionSchedules.release(
      providerOperationId,
      {},
      { idempotencyKey: stableKey },
    );
  }

  async listPaymentMethods(customerId: string): Promise<PaymentMethodInfo[]> {
    const stripe = this.getStripe();
    const [customer, methods] = await Promise.all([
      stripe.customers.retrieve(customerId),
      stripe.customers.listPaymentMethods(customerId, { type: "card" }),
    ]);
    if (customer.deleted) return [];
    const defaultPaymentMethod = customer.invoice_settings.default_payment_method;
    const defaultId = expandableId(defaultPaymentMethod);
    return deduplicatePaymentMethods(
      methods.data.map((method) => {
        const card = method.card;
        if (card === null || card === undefined) {
          throw new ProviderResponseError("stripe", "listPaymentMethods", {
            details: { field: "card" },
          });
        }
        const last4 = requireStripeText(card.last4, "listPaymentMethods", "card.last4");
        if (!/^\d{4}$/.test(last4)) {
          throw new ProviderResponseError("stripe", "listPaymentMethods", {
            details: { field: "card.last4" },
          });
        }
        const id = requireStripeText(method.id, "listPaymentMethods", "id");
        return {
          id,
          last4,
          brand: requireStripeText(card.brand, "listPaymentMethods", "card.brand"),
          expiryMonth: requireStripeInteger(
            card.exp_month,
            "listPaymentMethods",
            "card.exp_month",
            1,
          ),
          expiryYear: requireStripeInteger(card.exp_year, "listPaymentMethods", "card.exp_year", 1),
          isDefault: id === defaultId,
        };
      }),
    );
  }

  async previewSavedPaymentCharge(
    params: SavedPaymentChargeParams,
  ): Promise<SavedPaymentChargeQuote> {
    const price = await this.getStripe().prices.retrieve(params.productId);
    if (price.unit_amount == null) {
      throw new ProviderResponseError("stripe", "previewSavedPaymentCharge", {
        details: { field: "unit_amount" },
      });
    }
    const amountMinor = price.unit_amount * params.quantity;
    return {
      amountMinor: requireStripeInteger(amountMinor, "previewSavedPaymentCharge", "amount"),
      currency: requireStripeText(price.currency, "previewSavedPaymentCharge", "currency"),
    };
  }

  async chargeSavedPaymentMethod(
    params: SavedPaymentChargeParams,
  ): Promise<SavedPaymentChargeResult> {
    const stripe = this.getStripe();
    try {
      const price = await stripe.prices.retrieve(params.productId);
      if (
        price.unit_amount == null ||
        !Number.isSafeInteger(price.unit_amount * params.quantity) ||
        price.unit_amount * params.quantity !== params.expectedAmountMinor ||
        price.currency.toUpperCase() !== params.expectedCurrency.toUpperCase() ||
        (params.expectedTaxBehavior !== "unspecified" &&
          price.tax_behavior !== params.expectedTaxBehavior)
      ) {
        throw new SavedPaymentChargeRejectedError(
          "Stripe price does not match the claimed recharge terms",
        );
      }
    } catch (error) {
      if (error instanceof SavedPaymentChargeRejectedError) throw error;
      throw new SavedPaymentChargeRejectedError(
        "Stripe price could not be validated before charge",
        {
          cause: error,
        },
      );
    }
    let intent: Stripe.PaymentIntent;
    try {
      intent = await stripe.paymentIntents.create(
        {
          amount: params.expectedAmountMinor,
          currency: params.expectedCurrency.toLowerCase(),
          customer: params.customerId,
          payment_method: params.paymentMethodId,
          confirm: true,
          off_session: true,
          metadata: { ...params.metadata, price_id: params.productId },
        },
        { idempotencyKey: params.idempotencyKey },
      );
    } catch (error) {
      if (!(error instanceof Stripe.errors.StripeCardError) || !error.payment_intent) throw error;
      const declined = error.payment_intent;
      return {
        providerPaymentId: requireStripeText(declined.id, "chargeSavedPaymentMethod", "id"),
        status: "requires_payment_method",
        amountMinor: requireStripeInteger(declined.amount, "chargeSavedPaymentMethod", "amount"),
        currency: requireStripeText(declined.currency, "chargeSavedPaymentMethod", "currency"),
      };
    }
    const providerPaymentId = requireStripeText(intent.id, "chargeSavedPaymentMethod", "id");
    const status = paymentIntentStatus(intent);
    if (status === null) {
      throw new ProviderResponseError("stripe", "chargeSavedPaymentMethod", {
        details: { field: "status" },
      });
    }
    return {
      providerPaymentId,
      status,
      amountMinor: requireStripeInteger(intent.amount, "chargeSavedPaymentMethod", "amount"),
      currency: requireStripeText(intent.currency, "chargeSavedPaymentMethod", "currency"),
    };
  }

  async createCustomer(params: CreateCustomerParams): Promise<{ customerId: string }> {
    const stripe = this.getStripe();
    const idempotencyKey = requireStableKey(params.idempotencyKey);
    const customer = await stripe.customers.create(
      {
        email: params.email,
        name: params.name,
        metadata: params.metadata,
      },
      { idempotencyKey },
    );
    return {
      customerId: requireStripeText(customer.id, "createCustomer", "id"),
    };
  }

  async getInvoiceUrl(document: {
    providerInvoiceId: string | null;
    providerPaymentId: string | null;
  }): Promise<{ url: string } | null> {
    if (!document.providerInvoiceId) return null;
    const stripe = this.getStripe();
    const invoice = await stripe.invoices.retrieve(document.providerInvoiceId);
    return invoice.hosted_invoice_url === null
      ? null
      : {
          url: requireStripeText(invoice.hosted_invoice_url, "getInvoiceUrl", "hosted_invoice_url"),
        };
  }

  async changePlan(params: ChangePlanParams): Promise<{ providerOperationId?: string }> {
    const idempotencyKey = requireStableKey(params.idempotencyKey);
    const stripe = this.getStripe();
    const subscription = await stripe.subscriptions.retrieve(params.providerSubscriptionId);
    const item = subscriptionItem(subscription, "changePlan");
    if (params.effectiveAt === "next_billing_date") {
      const schedules = stripe.subscriptionSchedules;
      const schedule = await schedules.create(
        { from_subscription: params.providerSubscriptionId },
        scheduleOptions(idempotencyKey, "create"),
      );
      // From this point the schedule already exists. Even an explicit failure
      // of the next request leaves provider state changed and needs recovery.
      const scheduleId = requireStripeText(schedule.id, "changePlan", "schedule.id");
      let updateStarted = false;
      try {
        const currentPhase = schedule.phases[0];
        if (!currentPhase || schedule.phases.length !== 1) {
          throw new ProviderResponseError("stripe", "changePlan", {
            details: { field: "schedule.phases" },
          });
        }
        const nextPhase: Stripe.SubscriptionScheduleUpdateParams.Phase = {
          items: [{ price: params.productId, quantity: params.quantity ?? 1 }],
          start_date: currentPhase.end_date,
          proration_behavior: "none",
        };
        if (params.metadata) nextPhase.metadata = params.metadata;
        const phases = [schedulePhaseParams(currentPhase), nextPhase];
        updateStarted = true;
        await schedules.update(
          scheduleId,
          { phases, proration_behavior: "none" },
          scheduleOptions(idempotencyKey, "update"),
        );
        return { providerOperationId: scheduleId };
      } catch (cause) {
        if (!updateStarted || isDefinitiveProviderRejection(cause)) {
          try {
            await schedules.release(scheduleId, {}, scheduleOptions(idempotencyKey, "release"));
          } catch (releaseError) {
            throw new ProviderOperationOutcomeUnknownError(scheduleId, releaseError);
          }
          throw cause;
        }
        throw new ProviderOperationOutcomeUnknownError(scheduleId, cause);
      }
    }
    const updateParams: Stripe.SubscriptionUpdateParams = {
      items: [
        {
          id: item.id,
          price: params.productId,
          quantity: params.quantity ?? 1,
        },
      ],
      proration_behavior: stripeProrationBehavior(params.prorationBillingMode),
      payment_behavior:
        params.onPaymentFailure === "apply_change" ? "allow_incomplete" : "pending_if_incomplete",
    };
    if (params.metadata) updateParams.metadata = params.metadata;
    const updated = await stripe.subscriptions.update(params.providerSubscriptionId, updateParams, {
      idempotencyKey: scopedStableKey(idempotencyKey, "subscription-update"),
    });
    const latestInvoiceId = expandableId(updated.latest_invoice);
    return latestInvoiceId === null ? {} : { providerOperationId: latestInvoiceId };
  }

  async previewChangePlan(params: PreviewChangePlanParams): Promise<ChangePlanPreview> {
    const stripe = this.getStripe();
    const subscription = await stripe.subscriptions.retrieve(params.providerSubscriptionId);
    const item = subscriptionItem(subscription, "previewChangePlan");
    const invoice = await stripe.invoices.createPreview({
      customer: requireStripeText(
        expandableId(subscription.customer),
        "previewChangePlan",
        "subscription.customer",
      ),
      subscription: params.providerSubscriptionId,
      subscription_details: {
        items: [
          {
            id: item.id,
            price: params.productId,
            quantity: params.quantity ?? 1,
          },
        ],
        proration_behavior:
          params.effectiveAt === "next_billing_date"
            ? "none"
            : stripeProrationBehavior(params.prorationBillingMode),
      },
    });
    const price = await stripe.prices.retrieve(params.productId);
    const currentPeriodEnd = requireStripeInteger(
      item.current_period_end,
      "previewChangePlan",
      "subscription.items.current_period_end",
      1,
    );
    const lineItems = invoice.lines.data
      .filter((line) => line.parent !== null && line.parent.subscription_item_details !== null)
      .map((line) => {
        const operation = "previewChangePlan";
        const priceDetails = line.pricing?.price_details;
        if (!priceDetails) {
          throw new ProviderResponseError("stripe", operation, {
            details: { field: "invoice.lines.pricing.price_details" },
          });
        }
        const quantity =
          line.quantity === null
            ? 1
            : requireStripeInteger(line.quantity, operation, "invoice.lines.quantity", 1);
        const unitPrice = requireStripeNumber(
          line.pricing?.unit_amount_decimal,
          operation,
          "invoice.lines.pricing.unit_amount_decimal",
        );
        const subtotal = requireStripeInteger(
          line.subtotal,
          operation,
          "invoice.lines.subtotal",
          Number.MIN_SAFE_INTEGER,
        );
        const expectedSubtotal = unitPrice * quantity;
        const tax =
          line.taxes?.reduce(
            (total, taxItem) =>
              total + requireStripeInteger(taxItem.amount, operation, "invoice.lines.taxes.amount"),
            0,
          ) ?? 0;
        return {
          productId: requireStripeText(
            expandableId(priceDetails.price),
            operation,
            "invoice.lines.pricing.price_details.price",
          ),
          name: requireStripeText(line.description, operation, "invoice.lines.description"),
          unitPrice,
          quantity,
          prorationFactor: expectedSubtotal === 0 ? 1 : subtotal / expectedSubtotal,
          currency: requireStripeText(line.currency, operation, "invoice.lines.currency"),
          tax,
          subtotal,
        };
      });
    const result: ChangePlanPreview = {
      totalAmount: requireStripeInteger(invoice.total, "previewChangePlan", "invoice.total"),
      settlementAmount: requireStripeInteger(
        invoice.amount_due,
        "previewChangePlan",
        "invoice.amount_due",
      ),
      currency: requireStripeText(invoice.currency, "previewChangePlan", "invoice.currency"),
      lineItems,
      effectiveAt:
        params.effectiveAt === "next_billing_date"
          ? new Date(currentPeriodEnd * 1000).toISOString()
          : new Date(invoice.created * 1000).toISOString(),
      recurringCurrency: requireStripeText(price.currency, "previewChangePlan", "price.currency"),
      nextBillingDate: new Date(currentPeriodEnd * 1000).toISOString(),
      taxAmount:
        invoice.total_taxes?.reduce(
          (total, taxItem) =>
            total +
            requireStripeInteger(taxItem.amount, "previewChangePlan", "invoice.total_taxes.amount"),
          0,
        ) ?? 0,
    };
    if (price.unit_amount !== null) result.recurringAmount = price.unit_amount;
    return result;
  }
}

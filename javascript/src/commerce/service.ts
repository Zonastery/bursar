import { createHash } from "node:crypto";
import { z } from "zod";

import type { BillingCapability, CheckoutIntentCreate } from "../billing/contracts.js";
import type {
  BillingPreferences,
  BillingSubscriptionChange,
  BillingSubscriptionChangeInput,
  BillingSubscriptionState,
  CheckoutIntent,
} from "../billing/types/index.js";
import { Decimal } from "decimal.js";
import { loadConfigFromDict } from "../config.js";
import { offerIsAvailable } from "../config/availability.js";
import { providerExternalId, resolveProviderId } from "../config/parse-commerce.js";
import type {
  CommerceOffer,
  ParsedBursarConfig,
  ProviderReference,
  SubscriptionChangePolicy,
  SubscriptionOffer,
} from "../config/types.js";
import type { CreditsService } from "../credits/service.js";
import type { GetUserPlanResult, LedgerEntry } from "../credits/types/index.js";
import { ProviderResponseError, StoreError } from "../errors.js";
import { ProviderOperationOutcomeUnknownError } from "../providers/types.js";
import type {
  ChangePlanPreview,
  CheckoutParams,
  PaymentMethodInfo,
  PaymentProvider,
  PreviewChangePlanParams,
} from "../providers/types.js";
import { normalizeLogger } from "../shared/logger.js";
import { requireStableKey, scopedStableKey } from "../shared/idempotency.js";
import { isDefinitiveProviderRejection } from "../shared/provider-rejection.js";
import { normalizeProviderEnvironment } from "../providers/environment.js";
import { persistedDiagnosticSummary } from "../shared/diagnostics.js";
import type { JsonValue } from "../shared/json.js";
import {
  ActiveSubscriptionError,
  CheckoutCompletedError,
  CheckoutConflictError,
  CommerceResourceNotFoundError,
  CoreBillingDataUnavailableError,
  InvalidOfferQuantityError,
  ProviderCapabilityNotSupportedError,
  QuoteChangedError,
  UnknownOfferError,
} from "./errors.js";
import { CommerceProviderRegistry } from "./provider-registry.js";
import { classifySubscriptionChange } from "./plan-change.js";
import type {
  AccountCommerceOverview,
  AccountSubscriptionSummary,
  AutoRechargeInput,
  BillingDocumentRef,
  CommerceAutoRecharge,
  CommerceCheckoutKind,
  CommerceOptions,
  CommerceWebhookInput,
  CommerceWebhookResult,
  ConfirmPlanChangeInput,
  ConfirmPlanChangeResult,
  CreditSpendSource,
  CreateCheckoutInput,
  CreateCheckoutResult,
  GetInvoiceLinkInput,
  PlanChangeClassification,
  PlanChangePreviewResult,
  PortalSessionInput,
  PreferencePatch,
  PreviewPlanChangeInput,
  SubscriptionCommandResult,
  CancelAllSubscriptionsResult,
} from "./types.js";

const DEFAULT_CHECKOUT_INTENT_TTL_MS = 24 * 60 * 60 * 1_000;

const DEFAULT_PREFERENCES = {
  autoRecharge: false,
  overageProtection: true,
  emailNotifications: true,
  usageAlerts: true,
  invoiceReminders: false,
} as const;

function requireNonEmptyText(value: string, field: string): asserts value is string {
  if (!z.string().trim().min(1).safeParse(value).success) {
    throw new TypeError(`${field} must be a non-empty string`);
  }
}

function requireOptionalNonEmptyText(value: string | null | undefined, field: string): void {
  if (value !== null && value !== undefined) requireNonEmptyText(value, field);
}

function assertTrustedRegion(region: string | undefined): void {
  if (
    region !== undefined &&
    (typeof region !== "string" || !/^[A-Z]{2}(?:-[A-Z0-9]{1,3})?$/.test(region))
  ) {
    throw new TypeError("region must be an uppercase ISO region code");
  }
}

function assertCreateCheckoutInput(input: CreateCheckoutInput): void {
  requireNonEmptyText(input.subjectId, "subjectId");
  requireNonEmptyText(input.accountId, "accountId");
  requireNonEmptyText(input.offerKey, "offerKey");
  requireNonEmptyText(input.returnUrl, "returnUrl");
  requireNonEmptyText(input.cancelUrl, "cancelUrl");
  requireStableKey(input.operationKey, "operationKey");
  requireOptionalNonEmptyText(input.email, "email");
  requireOptionalNonEmptyText(input.provider, "provider");
  assertTrustedRegion(input.region);
  if (input.type !== undefined && input.type !== "subscription" && input.type !== "credit_pack") {
    throw new TypeError("type must be 'subscription' or 'credit_pack'");
  }
  if (input.metadata !== undefined) {
    const metadata = z.record(z.string().trim().min(1), z.string()).safeParse(input.metadata);
    if (!metadata.success) {
      throw new TypeError("metadata must contain non-empty keys and string values");
    }
  }
}

const TERMINAL_CHECKOUT_STATUSES = new Set(["failed", "cancelled", "requires_payment_method"]);
const CURRENT_SUBSCRIPTION_STATUSES = new Set(["active", "trialing", "past_due", "incomplete"]);
const TERMINAL_SUBSCRIPTION_STATUSES = new Set([
  "canceled",
  "unpaid",
  "paused",
  "incomplete_expired",
  "expired",
]);

function externalId(
  reference: ProviderReference,
  environment: CommerceOptions["providerEnvironment"],
): string {
  return resolveProviderId(providerExternalId(reference), environment);
}

function checkoutRedirectUrl(template: string, intentId: string): string {
  return template.replaceAll("{intentId}", encodeURIComponent(intentId));
}

const currencySchema = z
  .string()
  .regex(/^[A-Za-z]{3}$/u, "expected a three-letter ASCII currency")
  .transform((value) => value.toUpperCase());
const instantSchema = z.string().datetime({ offset: true });
const changePlanLineItemSchema = z
  .object({
    productId: z.string().trim().min(1),
    name: z.string().trim().min(1),
    unitPrice: z.number().finite(),
    quantity: z.number().finite().int().positive(),
    prorationFactor: z.number().finite(),
    currency: currencySchema,
    tax: z.number().finite(),
    subtotal: z.number().finite(),
  })
  .strict();
const changePlanPreviewSchema = z
  .object({
    totalAmount: z.number().finite(),
    settlementAmount: z.number().finite(),
    currency: currencySchema,
    lineItems: z.array(changePlanLineItemSchema),
    effectiveAt: instantSchema,
    recurringAmount: z.number().finite().optional(),
    recurringCurrency: currencySchema.optional(),
    nextBillingDate: instantSchema.optional(),
    taxAmount: z.number().finite().optional(),
    customerCredits: z.number().finite().optional(),
  })
  .strict();

function validatePlanPreview(
  value: ChangePlanPreview | JsonValue,
  provider: string,
  requireNextBillingDate: boolean,
): ChangePlanPreview {
  const parsed = changePlanPreviewSchema.safeParse(value);
  if (!parsed.success) {
    const issue = parsed.error.issues[0];
    throw new ProviderResponseError(provider, "previewChangePlan", {
      details: {
        field: issue?.path.length ? issue.path.join(".") : "response",
        validation: issue?.message,
      },
      cause: parsed.error,
    });
  }
  if (requireNextBillingDate && parsed.data.nextBillingDate === undefined) {
    throw new ProviderResponseError(provider, "previewChangePlan", {
      details: { field: "nextBillingDate" },
    });
  }
  return parsed.data;
}

function quoteFingerprint(preview: ChangePlanPreview): string {
  const financialFields = {
    totalAmount: preview.totalAmount,
    settlementAmount: preview.settlementAmount,
    currency: preview.currency.toUpperCase(),
    recurringAmount: preview.recurringAmount ?? null,
    recurringCurrency: preview.recurringCurrency?.toUpperCase() ?? null,
    taxAmount: preview.taxAmount ?? null,
    customerCredits: preview.customerCredits ?? null,
    nextBillingDate:
      preview.nextBillingDate === undefined
        ? null
        : new Date(preview.nextBillingDate).toISOString(),
    lineItems: preview.lineItems.map((item) => ({
      productId: item.productId,
      unitPrice: item.unitPrice,
      quantity: item.quantity,
      prorationFactor: item.prorationFactor,
      currency: item.currency.toUpperCase(),
      tax: item.tax,
      subtotal: item.subtotal,
    })),
  };
  return createHash("sha256").update(JSON.stringify(financialFields)).digest("hex");
}

function providerPlanChangeParams(
  policy: SubscriptionChangePolicy,
): Pick<PreviewChangePlanParams, "effectiveAt" | "prorationBillingMode"> {
  return {
    effectiveAt: policy.effective === "renewal" ? "next_billing_date" : "immediately",
    prorationBillingMode: policy.proration === "none" ? "do_not_bill" : "prorated_immediately",
  };
}

interface CheckoutDigest {
  accountId: string;
  cancelUrl: string;
  checkoutKind: string;
  email: string | null;
  metadata: [string, string][];
  offerKey: string;
  provider: string;
  quantity: number;
  region?: string;
  returnUrl: string;
}

interface ResolvedOffer {
  config: ParsedBursarConfig;
  offerKey: string;
  offer: CommerceOffer;
}

interface PlanChangeContext {
  subscription: BillingSubscriptionState;
  provider: PaymentProvider;
  targetOfferId: string;
  targetOffer: SubscriptionOffer;
  targetProductId: string;
  targetInterval: "day" | "week" | "month" | "year";
  classification: PlanChangeClassification;
  policy?: SubscriptionChangePolicy;
}

/** Minimal credit boundary required by commerce orchestration. */
export type CommerceCredits = Pick<
  CreditsService,
  | "getBalance"
  | "getAvailable"
  | "getBucketBalances"
  | "getUserPlan"
  | "checkAllowance"
  | "listLedgerEntries"
  | "listUsageCharges"
  | "getLedgerEntry"
>;

class CommerceAutoRechargeService implements CommerceAutoRecharge {
  constructor(
    private readonly commerce: CommerceService,
    private readonly providerByName: (name: string) => Promise<PaymentProvider>,
  ) {}

  async getStatus(input: Pick<AutoRechargeInput, "accountId">) {
    const provider = await this.commerce.providerForAccount(input.accountId);
    return this.commerce.billing.autoRecharge.getStatus({
      userId: input.accountId,
      provider,
    });
  }

  async enable(input: AutoRechargeInput) {
    const [provider, balance] = await Promise.all([
      this.commerce.providerForAccount(input.accountId),
      this.commerce.credits.getBalance(input.accountId),
    ]);
    return this.commerce.billing.autoRecharge.enable({
      userId: input.accountId,
      provider,
      balance: balance.balance,
      returnUrl: input.returnUrl,
    });
  }

  async disable(input: Pick<AutoRechargeInput, "accountId">): Promise<void> {
    await this.commerce.billing.autoRecharge.disable(input.accountId);
  }

  async retry(input: AutoRechargeInput) {
    const [provider, balance] = await Promise.all([
      this.commerce.providerForAccount(input.accountId),
      this.commerce.credits.getBalance(input.accountId),
    ]);
    const result = await this.commerce.billing.autoRecharge.retry({
      userId: input.accountId,
      provider,
      balance: balance.balance,
      returnUrl: input.returnUrl,
    });
    if (result.outcome === "not_configured") return null;
    return this.commerce.billing.autoRecharge.getStatus({
      userId: input.accountId,
      provider,
    });
  }

  async processIfNeeded(input: AutoRechargeInput) {
    const profile = await this.commerce.billing.getAutoRechargeProfile(input.accountId);
    if (!profile?.enabled || profile.state !== "active") {
      return { outcome: "disabled" as const };
    }
    const [provider, balance] = await Promise.all([
      profile.provider
        ? this.providerByName(profile.provider)
        : this.commerce.providerForAccount(input.accountId),
      this.commerce.credits.getBalance(input.accountId),
    ]);
    return this.commerce.billing.autoRecharge.processIfNeeded({
      userId: input.accountId,
      provider,
      balance: balance.balance,
      returnUrl: input.returnUrl,
    });
  }
}

/** Framework-independent catalog, billing-state, and provider coordinator. */
export class CommerceService {
  readonly autoRecharge: CommerceAutoRecharge;
  private readonly providers: CommerceProviderRegistry;
  readonly logger: ReturnType<typeof normalizeLogger>;

  constructor(
    readonly billing: BillingCapability,
    readonly credits: CommerceCredits,
    readonly options: CommerceOptions,
  ) {
    if (
      options.checkoutIntentTtlMs !== undefined &&
      (!Number.isSafeInteger(options.checkoutIntentTtlMs) || options.checkoutIntentTtlMs <= 0)
    ) {
      throw new TypeError("checkoutIntentTtlMs must be a positive safe integer");
    }
    const providerEnvironment = normalizeProviderEnvironment(options.providerEnvironment);
    this.logger = normalizeLogger(options.logger);
    this.providers = new CommerceProviderRegistry(options, {
      tenantId: options.tenantId,
      providerEnvironment,
      eventSink: billing,
    });
    this.autoRecharge = new CommerceAutoRechargeService(this, (name) => this.providers.get(name));
  }

  clearProviderCache(): void {
    this.providers.clear();
  }

  private async activeConfig(): Promise<ParsedBursarConfig> {
    const raw = await this.billing.getActiveCatalogDocument();
    if (!raw) {
      throw new CoreBillingDataUnavailableError("The active commerce catalog is unavailable");
    }
    try {
      return loadConfigFromDict(raw, this.options.providerEnvironment);
    } catch (error) {
      throw new CoreBillingDataUnavailableError("The active commerce catalog is invalid", error);
    }
  }

  private async resolveOffer(input: {
    offerKey: string;
    type?: CommerceCheckoutKind;
  }): Promise<ResolvedOffer> {
    const config = await this.activeConfig();
    const offer = config.commerce.offers[input.offerKey];
    if (!offer) throw new UnknownOfferError(`Unknown offer '${input.offerKey}'`);
    this.assertOfferType(offer, input.type);
    return { config, offerKey: input.offerKey, offer };
  }

  private assertOfferType(offer: CommerceOffer, type?: CommerceCheckoutKind): void {
    if (!type) return;
    const expected = type === "credit_pack" ? "topup" : "subscription";
    if (offer.type !== expected) {
      throw new UnknownOfferError(`Offer is not a ${type} offer`);
    }
  }

  private quantity(offer: CommerceOffer, requested?: number): number {
    if (offer.type === "subscription") {
      if (requested != null && requested !== 1) {
        throw new InvalidOfferQuantityError("Subscription quantity must be 1", 1, 1);
      }
      return 1;
    }
    const quantity = requested ?? offer.quantity.default;
    if (!Number.isSafeInteger(quantity) || quantity < offer.quantity.minimum) {
      throw new InvalidOfferQuantityError(
        `Minimum quantity is ${offer.quantity.minimum}`,
        offer.quantity.minimum,
        offer.quantity.maximum,
      );
    }
    if (quantity > offer.quantity.maximum) {
      throw new InvalidOfferQuantityError(
        `Maximum quantity is ${offer.quantity.maximum}`,
        offer.quantity.minimum,
        offer.quantity.maximum,
      );
    }
    return quantity;
  }

  async providerForAccount(accountId: string, offer?: CommerceOffer): Promise<PaymentProvider> {
    const subscription = await this.billing.getUserSubscription(accountId);
    const customer = await this.billing.getCustomerByUserId(accountId, subscription?.provider);
    return this.providers.select({
      current: subscription?.provider ?? customer?.provider,
      offer,
    });
  }

  async createCheckout(input: CreateCheckoutInput): Promise<CreateCheckoutResult> {
    assertCreateCheckoutInput(input);
    return this.createCheckoutAttempt(input, 0);
  }

  private async createCheckoutAttempt(
    input: CreateCheckoutInput,
    attempt: number,
  ): Promise<CreateCheckoutResult> {
    const findWinner = () =>
      this.billing.findCheckoutIntent(input.subjectId, input.operationKey, input.provider);
    const replay = await findWinner();
    if (replay && input.provider && replay.intent.provider !== input.provider) {
      throw new CheckoutConflictError(
        "This operation key is already bound to a different checkout request",
      );
    }
    let resolved: ResolvedOffer;
    let expectedRevisionId: string | undefined;
    if (replay) {
      const config = loadConfigFromDict(replay.catalog, this.options.providerEnvironment);
      const offer = config.commerce.offers[input.offerKey];
      if (!offer)
        throw new CheckoutConflictError(
          "This operation key is already bound to a different checkout request",
        );
      try {
        this.assertOfferType(offer, input.type);
      } catch {
        throw new CheckoutConflictError(
          "This operation key is already bound to a different checkout request",
        );
      }
      resolved = { config, offerKey: input.offerKey, offer };
    } else {
      const revision = await this.billing.getActiveCatalogRevision();
      if (!revision)
        throw new CoreBillingDataUnavailableError("The active commerce catalog is unavailable");
      expectedRevisionId = revision.id;
      const config = loadConfigFromDict(revision.config, this.options.providerEnvironment);
      const offer = config.commerce.offers[input.offerKey];
      if (!offer) {
        if (attempt === 0 && (await findWinner())) return this.createCheckoutAttempt(input, 1);
        throw new UnknownOfferError(`Unknown offer '${input.offerKey}'`);
      }
      this.assertOfferType(offer, input.type);
      resolved = { config, offerKey: input.offerKey, offer };
    }
    let quantity: number;
    try {
      quantity = this.quantity(resolved.offer, input.quantity);
    } catch (error) {
      if (replay)
        throw new CheckoutConflictError(
          "This operation key is already bound to a different checkout request",
        );
      if (attempt === 0 && (await findWinner())) return this.createCheckoutAttempt(input, 1);
      throw error;
    }
    const accountState = await Promise.all([
      this.billing.getBlockingSubscription(input.accountId),
      this.billing.getCustomerByUserId(input.accountId),
    ]);
    if (!replay && resolved.offer.type === "subscription" && accountState[0]) {
      if (attempt === 0 && (await findWinner())) return this.createCheckoutAttempt(input, 1);
      throw new ActiveSubscriptionError();
    }

    let provider: PaymentProvider;
    try {
      provider = await this.providers.select({
        requested: replay?.intent.provider ?? input.provider,
        current: accountState[1]?.provider,
        offer: resolved.offer,
      });
    } catch (error) {
      if (!replay && attempt === 0 && (await findWinner()))
        return this.createCheckoutAttempt(input, 1);
      throw error;
    }
    const reference = resolved.offer.providers[provider.provider];
    if (!reference) throw new UnknownOfferError("Offer has no reference for the selected provider");
    const productId = externalId(reference, this.options.providerEnvironment);
    const customer = await this.billing.getCustomerByUserId(input.accountId, provider.provider);

    interface CheckoutMetadata {
      [key: string]: string;
    }

    const metadata: CheckoutMetadata = {
      ...(input.metadata ?? {}),
      bursar_account_id: input.accountId,
    };
    if (resolved.offer.type === "subscription") {
      metadata.plan_slug = resolved.offer.plan;
      metadata.billing_interval = resolved.offer.billingInterval.unit;
    } else {
      metadata.credits = resolved.offer.creditsPerUnit.mul(quantity).toString();
      metadata.quantity = String(quantity);
    }

    const digestValue: CheckoutDigest = {
      accountId: input.accountId,
      cancelUrl: input.cancelUrl,
      checkoutKind: resolved.offer.type,
      email: input.email ?? null,
      metadata: Object.entries(metadata).sort(([left], [right]) =>
        left < right ? -1 : left > right ? 1 : 0,
      ),
      offerKey: resolved.offerKey,
      provider: provider.provider,
      quantity,
      returnUrl: input.returnUrl,
    };
    if (input.region !== undefined) digestValue.region = input.region;
    const digest = (value: CheckoutDigest) =>
      createHash("sha256")
        .update(JSON.stringify(value, Object.keys(value).sort()))
        .digest("hex");
    const requestDigest = digest(digestValue);
    const expiresAt = () =>
      new Date(
        Date.now() + (this.options.checkoutIntentTtlMs ?? DEFAULT_CHECKOUT_INTENT_TTL_MS),
      ).toISOString();
    const createIntent = () => {
      const request: CheckoutIntentCreate = {
        subjectId: input.subjectId,
        accountId: input.accountId,
        provider: provider.provider,
        operationKey: input.operationKey,
        checkoutKind: resolved.offer.type === "subscription" ? "subscription" : "credit_topup",
        productKey: resolved.offerKey,
        requestDigest,
        providerCustomerId: customer?.providerCustomerId ?? null,
        expiresAt: expiresAt(),
      };
      if (input.region !== undefined) request.region = input.region;
      if (expectedRevisionId) request.expectedRevisionId = expectedRevisionId;
      return this.billing.createOrGetCheckoutIntent(request);
    };

    let intent: CheckoutIntent;
    try {
      intent = replay?.intent ?? (await createIntent());
    } catch (error) {
      if (
        attempt === 0 &&
        ((error instanceof StoreError && error.details?.sqlState === "40001") ||
          (await findWinner()))
      )
        return this.createCheckoutAttempt(input, 1);
      throw error;
    }
    if (intent.requestDigest !== requestDigest && !replay && attempt === 0) {
      return this.createCheckoutAttempt(input, 1);
    }
    if (intent.requestDigest !== requestDigest) {
      throw new CheckoutConflictError(
        "This operation key is already bound to a different checkout request",
      );
    }
    if (intent.status === "completed") throw new CheckoutCompletedError();
    if (intent.status !== "open") {
      throw new CheckoutConflictError(
        "This checkout operation is terminal; start a new checkout with a new operation key",
      );
    }
    if (new Date(intent.expiresAt).getTime() <= Date.now()) {
      await this.billing.updateCheckoutIntent(intent.id, { status: "expired" });
      throw new CheckoutConflictError(
        "This checkout operation expired; start a new checkout with a new operation key",
      );
    }
    if (intent.checkoutUrl) {
      if (intent.providerSessionId && provider.getCheckoutSessionStatus) {
        const providerState = await provider.getCheckoutSessionStatus(intent.providerSessionId);
        if (providerState?.paymentStatus === "succeeded") {
          await this.billing.updateCheckoutIntent(intent.id, {
            status: "completed",
          });
          throw new CheckoutCompletedError();
        }
        if (
          providerState !== null &&
          TERMINAL_CHECKOUT_STATUSES.has(providerState.paymentStatus ?? "")
        ) {
          await this.billing.updateCheckoutIntent(intent.id, {
            status: "failed",
          });
          throw new CheckoutConflictError(
            "This checkout operation is no longer active; start a new checkout with a new operation key",
          );
        }
      }
      return {
        intentId: intent.id,
        url: intent.checkoutUrl,
        provider: provider.provider,
        offerKey: resolved.offerKey,
      };
    }

    const checkoutParams: CheckoutParams = {
      accountId: input.accountId,
      productId,
      type: resolved.offer.type === "subscription" ? "subscription" : "credit_pack",
      quantity,
      returnUrl: checkoutRedirectUrl(input.returnUrl, intent.id),
      cancelUrl: checkoutRedirectUrl(input.cancelUrl, intent.id),
      metadata: { ...metadata, checkout_intent_id: intent.id },
      idempotencyKey: `bursar:checkout:${intent.id}`,
    };
    if (resolved.offer.type === "subscription" && resolved.offer.trial)
      checkoutParams.trial = resolved.offer.trial;
    if (intent.providerCustomerId) checkoutParams.customerId = intent.providerCustomerId;
    if (input.email) checkoutParams.email = input.email;
    await this.options.validateCheckout?.({
      provider: provider.provider,
      productId,
      offer: resolved.offer,
    });
    // Paddle has no idempotent create. Persist the dispatch before calling it
    // so a race or a lost response cannot create a second chargeable checkout.
    if (provider.provider === "paddle" && !(await this.billing.claimCheckoutDispatch(intent.id))) {
      throw new CheckoutConflictError(
        "Paddle checkout was already dispatched and awaits reconciliation",
      );
    }
    const session = await provider.createCheckoutSession(checkoutParams);
    // Publish the session only after all local customer writes have succeeded.
    if (session.customerId && session.customerId !== customer?.providerCustomerId) {
      await this.billing.upsertCustomer(
        provider.provider,
        session.customerId,
        input.accountId,
        input.email ?? null,
      );
    }
    await this.billing.updateCheckoutIntent(intent.id, {
      providerSessionId: session.providerSessionId,
      checkoutUrl: session.url,
    });
    return {
      intentId: intent.id,
      url: session.url,
      provider: provider.provider,
      offerKey: resolved.offerKey,
    };
  }

  async getCheckoutStatus(input: { intentId: string; subjectId: string }) {
    const intent = await this.billing.getCheckoutIntent(input.intentId, input.subjectId);
    if (!intent) throw new CommerceResourceNotFoundError("Checkout intent not found");
    const expired = intent.status === "open" && new Date(intent.expiresAt).getTime() <= Date.now();
    return {
      intentId: intent.id,
      status: expired
        ? ("expired" as const)
        : intent.status === "open"
          ? ("pending" as const)
          : intent.status === "completed"
            ? ("succeeded" as const)
            : intent.status,
    };
  }

  async cancelSubscription(input: {
    accountId: string;
    operationKey: string;
  }): Promise<SubscriptionCommandResult> {
    requireStableKey(input.operationKey, "operationKey");
    const subscription = await this.billing.getUserSubscription(input.accountId);
    if (!subscription?.providerSubscriptionId) {
      throw new CommerceResourceNotFoundError("No active subscription found");
    }
    if (!["active", "trialing", "past_due"].includes(subscription.status ?? "")) {
      return { ok: true };
    }
    const provider = await this.providers.get(subscription.provider);
    if (!provider.cancelSubscription) {
      throw new ProviderCapabilityNotSupportedError(provider.provider, "cancelSubscription");
    }
    await provider.cancelSubscription(
      subscription.providerSubscriptionId,
      scopedStableKey(input.operationKey, "cancel-subscription", [
        subscription.provider,
        subscription.providerSubscriptionId,
      ]),
    );
    await this.billing.ingestBillingEvent({
      provider: subscription.provider,
      eventId: `cancel_${input.accountId}_${input.operationKey}`,
      eventType: "subscription.cancellation_scheduled",
      occurredAt: new Date().toISOString(),
      accountId: input.accountId,
      customer: { providerCustomerId: subscription.providerCustomerId },
      subscription: {
        providerSubscriptionId: subscription.providerSubscriptionId,
        cancelAtPeriodEnd: true,
      },
    });
    return { ok: true, pending: true };
  }

  async reactivateSubscription(input: {
    accountId: string;
    operationKey: string;
  }): Promise<SubscriptionCommandResult> {
    requireStableKey(input.operationKey, "operationKey");
    const subscription = await this.billing.getUserSubscription(input.accountId);
    if (!subscription?.providerSubscriptionId) {
      throw new CommerceResourceNotFoundError("No subscription found");
    }
    if (
      (subscription.status === "active" && !subscription.cancelAtPeriodEnd) ||
      (!subscription.cancelAtPeriodEnd && subscription.status !== "canceled")
    ) {
      return { ok: true };
    }
    const provider = await this.providers.get(subscription.provider);
    if (!provider.reactivateSubscription) {
      throw new ProviderCapabilityNotSupportedError(provider.provider, "reactivateSubscription");
    }
    await provider.reactivateSubscription(
      subscription.providerSubscriptionId,
      scopedStableKey(input.operationKey, "reactivate-subscription", [
        subscription.provider,
        subscription.providerSubscriptionId,
      ]),
    );
    await this.billing.ingestBillingEvent({
      provider: subscription.provider,
      eventId: `reactivate_${input.accountId}_${input.operationKey}`,
      eventType: "subscription.cancellation_unscheduled",
      occurredAt: new Date().toISOString(),
      accountId: input.accountId,
      customer: { providerCustomerId: subscription.providerCustomerId },
      subscription: {
        providerSubscriptionId: subscription.providerSubscriptionId,
        cancelAtPeriodEnd: false,
      },
    });
    return { ok: true, pending: true };
  }

  async cancelAllSubscriptions(input: {
    accountId: string;
    operationKey: string;
  }): Promise<CancelAllSubscriptionsResult> {
    requireStableKey(input.operationKey, "operationKey");
    const subscriptions = await this.billing.listCancellableSubscriptions(input.accountId);
    const results = await Promise.all(
      subscriptions.map(async (subscription) => {
        try {
          const provider = await this.providers.get(subscription.provider);
          if (!provider.cancelSubscription) {
            throw new ProviderCapabilityNotSupportedError(provider.provider, "cancelSubscription");
          }
          const operationKey = scopedStableKey(input.operationKey, "cancel-all", [
            subscription.provider,
            subscription.providerSubscriptionId,
          ]);
          await provider.cancelSubscription(subscription.providerSubscriptionId, operationKey);
          await this.billing.ingestBillingEvent({
            provider: subscription.provider,
            eventId: `cancel_all_${input.accountId}_${operationKey}`,
            eventType: "subscription.cancellation_scheduled",
            occurredAt: new Date().toISOString(),
            accountId: input.accountId,
            customer: { providerCustomerId: subscription.providerCustomerId },
            subscription: {
              providerSubscriptionId: subscription.providerSubscriptionId,
              cancelAtPeriodEnd: true,
            },
          });
          return {
            provider: subscription.provider,
            providerSubscriptionId: subscription.providerSubscriptionId,
            canceled: true,
            error: null,
          };
        } catch (error) {
          return {
            provider: subscription.provider,
            providerSubscriptionId: subscription.providerSubscriptionId,
            canceled: false,
            error: error instanceof Error ? error.message : String(error),
          };
        }
      }),
    );
    const failures = results.filter((result) => !result.canceled);
    if (failures.length) {
      throw new AggregateError(
        failures.map((failure) => new Error(failure.error ?? "Subscription cancellation failed")),
        "One or more subscriptions could not be cancelled",
      );
    }
    return {
      accountId: input.accountId,
      canceledCount: results.length,
      subscriptions: results,
    };
  }

  private accountSubscriptionSummary(
    accountId: string,
    subscription: BillingSubscriptionState | null,
    entitlement: GetUserPlanResult,
    config: ParsedBursarConfig,
    pending: BillingSubscriptionChange | null,
  ): AccountSubscriptionSummary {
    let pendingChange: AccountSubscriptionSummary["pendingChange"] = null;
    if (pending) {
      const planKey = pending.toOffer.plan;
      const interval = pending.toOffer.interval;
      if (
        !planKey ||
        !config.plans[planKey] ||
        (interval !== "day" &&
          interval !== "week" &&
          interval !== "month" &&
          interval !== "year") ||
        !pending.effectiveAt
      ) {
        throw new CoreBillingDataUnavailableError(
          "Pending subscription change has incomplete catalog context",
        );
      }
      pendingChange = {
        planKey,
        interval,
        intervalCount: pending.toOffer.intervalCount,
        effectiveAt: pending.effectiveAt,
        scheduled:
          pending.effective === "renewal" && pending.errorMessage !== "provider_outcome_unknown",
        providerOutcomeUnknown: pending.errorMessage === "provider_outcome_unknown",
        providerOperationId: pending.providerOperationId ?? null,
      };
    }
    const status = subscription?.status ?? null;
    const isCurrent = status != null && CURRENT_SUBSCRIPTION_STATUSES.has(status);
    const isEntitled = entitlement.planKey != null;
    const planKey = entitlement.planKey ?? (isCurrent ? (subscription?.plan ?? null) : null);
    if (planKey && !config.plans[planKey]) {
      throw new CoreBillingDataUnavailableError("The account plan is not present in the catalog");
    }
    const inGrace =
      status === "past_due" &&
      subscription?.graceEndsAt != null &&
      Date.parse(subscription.graceEndsAt) > Date.now();
    return {
      accountId,
      planKey,
      status,
      lifecycleState: status ?? "none",
      accessState: isEntitled ? (inGrace ? "grace" : "entitled") : status ? "blocked" : "none",
      isCurrent,
      isEntitled,
      isBlockingCheckout: status != null && CURRENT_SUBSCRIPTION_STATUSES.has(status),
      isCancellable:
        status != null &&
        ["active", "trialing", "past_due"].includes(status) &&
        !subscription?.cancelAtPeriodEnd,
      isTerminal: status != null && TERMINAL_SUBSCRIPTION_STATUSES.has(status),
      subscription,
      pendingChange,
    };
  }

  async getAccountSubscriptionSummary(accountId: string): Promise<AccountSubscriptionSummary> {
    const [subscription, entitlement, config] = await Promise.all([
      this.billing.getUserSubscription(accountId),
      this.credits.getUserPlan(accountId),
      this.activeConfig(),
    ]);
    const pending = subscription
      ? await this.billing.getOpenBillingSubscriptionChange(
          subscription.provider,
          subscription.providerSubscriptionId,
        )
      : null;
    return this.accountSubscriptionSummary(accountId, subscription, entitlement, config, pending);
  }

  private async planChangeContext(input: PreviewPlanChangeInput): Promise<PlanChangeContext> {
    const [subscription, entitlement, resolved] = await Promise.all([
      this.billing.getActiveSubscription(input.accountId),
      this.credits.getUserPlan(input.accountId),
      this.resolveOffer({
        offerKey: input.offerKey,
        type: "subscription",
      }),
    ]);
    if (!subscription?.providerSubscriptionId) {
      throw new CommerceResourceNotFoundError("No active subscription found");
    }
    if (resolved.offer.type !== "subscription") throw new UnknownOfferError();
    assertTrustedRegion(input.region);
    const region = input.region;
    if (!offerIsAvailable(resolved.offer.availability, region)) {
      throw new UnknownOfferError("Target offer is outside its availability");
    }
    const provider = await this.providers.select({
      requested: subscription.provider,
      current: subscription.provider,
      offer: resolved.offer,
    });
    const reference = resolved.offer.providers[provider.provider];
    if (!reference) throw new UnknownOfferError("Target offer is unavailable from the provider");
    const persistedOffer =
      "priceId" in reference
        ? await this.billing.resolveOffer(
            provider.provider,
            null,
            externalId(reference, this.options.providerEnvironment),
          )
        : reference.type === "dodo_product"
          ? await this.billing.resolveOffer(
              provider.provider,
              externalId(reference, this.options.providerEnvironment),
              null,
            )
          : await this.billing.resolveOfferByLookup(
              provider.provider,
              externalId(reference, this.options.providerEnvironment),
            );
    if (!persistedOffer) {
      throw new CommerceResourceNotFoundError(
        "Target offer is not present in persisted billing state",
      );
    }
    if (persistedOffer.offerKey !== input.offerKey) {
      throw new CoreBillingDataUnavailableError(
        "Target provider reference resolves to a different offer",
      );
    }
    if (!subscription.offerKey) {
      throw new CoreBillingDataUnavailableError("Current subscription offer is unknown");
    }
    const currentPlan = entitlement.planKey ?? subscription.plan;
    if (!currentPlan) {
      throw new CommerceResourceNotFoundError("Current subscription plan is unknown");
    }
    const { classification, targetInterval, policy } = classifySubscriptionChange(
      resolved.config,
      currentPlan,
      subscription.interval,
      resolved.offer,
      subscription.intervalCount,
      subscription.offerKey === persistedOffer.offerKey,
    );
    return {
      subscription,
      provider,
      targetOfferId: persistedOffer.offerId,
      targetOffer: resolved.offer,
      targetProductId: externalId(reference, this.options.providerEnvironment),
      targetInterval,
      classification,
      policy,
    };
  }

  private async refreshPlanPreview(context: PlanChangeContext): Promise<ChangePlanPreview> {
    if (!context.provider.previewChangePlan) {
      throw new ProviderCapabilityNotSupportedError(context.provider.provider, "previewChangePlan");
    }
    const preview = await context.provider.previewChangePlan({
      providerSubscriptionId: context.subscription.providerSubscriptionId,
      productId: context.targetProductId,
      ...providerPlanChangeParams(context.policy!),
    });
    return validatePlanPreview(
      preview,
      context.provider.provider,
      context.policy!.effective === "renewal",
    );
  }

  async previewPlanChange(input: PreviewPlanChangeInput): Promise<PlanChangePreviewResult> {
    const context = await this.planChangeContext(input);
    if (context.classification === "unchanged") {
      return {
        unchanged: true,
        classification: "unchanged",
        scheduled: false,
        planId: context.targetOffer.plan,
        interval: context.targetInterval,
        intervalCount: context.targetOffer.billingInterval.count,
      };
    }
    const preview = await this.refreshPlanPreview(context);
    return {
      unchanged: false,
      classification: context.classification,
      scheduled: context.policy!.effective === "renewal",
      planId: context.targetOffer.plan,
      interval: context.targetInterval,
      intervalCount: context.targetOffer.billingInterval.count,
      preview,
      quoteFingerprint: quoteFingerprint(preview),
    };
  }

  private replayPlanChange(
    change: BillingSubscriptionChange,
    input: ConfirmPlanChangeInput,
  ): ConfirmPlanChangeResult {
    if (
      change.toOffer.offerKey !== input.offerKey ||
      (change.region ?? null) !== (input.region?.trim().toUpperCase() ?? null) ||
      change.quoteFingerprint !== input.quoteFingerprint
    ) {
      throw new CheckoutConflictError(
        "Plan change operation key was reused with different parameters",
      );
    }
    if (change.state === "failed" || change.state === "canceled") {
      throw new CheckoutConflictError("Plan change operation is terminal; use a new operation key");
    }
    const applied = change.state === "applied";
    const unknown = !applied && change.errorMessage === "provider_outcome_unknown";
    return {
      success: true,
      pending: !applied,
      unchanged: applied,
      scheduled: !applied && change.effective === "renewal" && !unknown,
      providerOutcomeUnknown: unknown,
      effectiveAt: change.effectiveAt ?? undefined,
      planId: change.toOffer.plan,
      interval: change.toOffer.interval,
      intervalCount: change.toOffer.intervalCount,
    };
  }

  async confirmPlanChange(input: ConfirmPlanChangeInput): Promise<ConfirmPlanChangeResult> {
    requireStableKey(input.operationKey, "operationKey");
    const subscription = await this.billing.getActiveSubscription(input.accountId);
    if (subscription) {
      const prior = await this.billing.findBillingSubscriptionChange(
        subscription.provider,
        subscription.providerSubscriptionId,
        input.operationKey,
      );
      if (prior) return this.replayPlanChange(prior, input);
    }
    const context = await this.planChangeContext(input);
    if (context.classification === "unchanged") {
      return {
        success: true,
        unchanged: true,
        planId: context.targetOffer.plan,
        interval: context.targetInterval,
        intervalCount: context.targetOffer.billingInterval.count,
      };
    }
    const existing = await this.billing.getOpenBillingSubscriptionChange(
      context.subscription.provider,
      context.subscription.providerSubscriptionId,
    );
    if (existing) {
      if (existing.idempotencyKey === input.operationKey) {
        return this.replayPlanChange(existing, input);
      }
      throw new CheckoutConflictError("A plan change is already awaiting reconciliation");
    }
    const preview = await this.refreshPlanPreview(context);
    const fingerprint = quoteFingerprint(preview);
    const refreshed: PlanChangePreviewResult = {
      unchanged: false,
      classification: context.classification,
      scheduled: context.policy!.effective === "renewal",
      planId: context.targetOffer.plan,
      interval: context.targetInterval,
      intervalCount: context.targetOffer.billingInterval.count,
      preview,
      quoteFingerprint: fingerprint,
    };
    if (!input.quoteFingerprint || input.quoteFingerprint !== fingerprint) {
      throw new QuoteChangedError(refreshed);
    }
    if (!context.provider.changePlan) {
      throw new ProviderCapabilityNotSupportedError(context.provider.provider, "changePlan");
    }

    const scheduled = context.policy!.effective === "renewal";
    const effectiveAt = scheduled ? preview.nextBillingDate : preview.effectiveAt;
    if (!effectiveAt) {
      throw new CoreBillingDataUnavailableError(
        "The provider did not return the scheduled change date",
      );
    }
    const changeInput: BillingSubscriptionChangeInput = {
      provider: context.subscription.provider,
      providerSubscriptionId: context.subscription.providerSubscriptionId,
      toOfferId: context.targetOfferId,
      effectiveAt,
      effective: context.policy!.effective,
      idempotencyKey: input.operationKey,
      quoteFingerprint: input.quoteFingerprint,
      prorationBehavior: context.policy!.proration === "none" ? "none" : "invoice_immediately",
    };
    if (input.region !== undefined) changeInput.region = input.region;
    const change = await this.billing.createBillingSubscriptionChange(changeInput);
    if (change.created === false) return this.replayPlanChange(change, input);
    if (change.created !== true)
      throw new StoreError("Plan change creation did not establish ownership", {
        indeterminate: true,
      });
    const providerChangeKey = scopedStableKey(change.id, "plan-change", [
      context.subscription.provider,
      context.subscription.providerSubscriptionId,
    ]);

    let cancellationWasReactivated = false;
    let providerOperationId: string | null = null;
    let providerMutationStarted = false;
    try {
      if (context.subscription.cancelAtPeriodEnd) {
        if (!context.provider.reactivateSubscription) {
          throw new ProviderCapabilityNotSupportedError(
            context.provider.provider,
            "reactivateSubscription",
          );
        }
        if (!context.provider.cancelSubscription) {
          throw new ProviderCapabilityNotSupportedError(
            context.provider.provider,
            "cancelSubscription",
          );
        }
        providerMutationStarted = true;
        await context.provider.reactivateSubscription(
          context.subscription.providerSubscriptionId,
          scopedStableKey(providerChangeKey, "keep"),
        );
        cancellationWasReactivated = true;
      }
      providerMutationStarted = true;
      const result = await context.provider.changePlan({
        providerSubscriptionId: context.subscription.providerSubscriptionId,
        productId: context.targetProductId,
        ...providerPlanChangeParams(context.policy!),
        onPaymentFailure: context.policy!.paymentFailure,
        metadata: {
          bursar_account_id: input.accountId,
          plan_slug: context.targetOffer.plan,
          billing_interval: context.targetInterval,
        },
        idempotencyKey: providerChangeKey,
      });
      providerOperationId =
        result && "providerOperationId" in result ? (result.providerOperationId ?? null) : null;
    } catch (error) {
      const settled = await this.billing.findBillingSubscriptionChange(
        context.subscription.provider,
        context.subscription.providerSubscriptionId,
        input.operationKey,
      );
      if (settled?.state === "applied") return this.replayPlanChange(settled, input);
      if (error instanceof ProviderOperationOutcomeUnknownError) {
        try {
          await this.billing.updateBillingSubscriptionChange(change.id, {
            state: scheduled ? "scheduled" : "awaiting_payment",
            providerOperationId: error.providerOperationId,
            errorMessage: "provider_outcome_unknown",
          });
        } catch {
          // A verified webhook may have settled the change concurrently.
        }
        throw error;
      }
      if (providerMutationStarted && !isDefinitiveProviderRejection(error)) {
        // A webhook may already have settled the receipt. Never regress it.
        try {
          await this.billing.updateBillingSubscriptionChange(change.id, {
            state: scheduled ? "scheduled" : "awaiting_payment",
            errorMessage: "provider_outcome_unknown",
          });
        } catch {
          // Preserve the provider error; the original receipt remains the fence.
        }
        throw error;
      }
      const failure = error;
      if (cancellationWasReactivated) {
        try {
          await context.provider.cancelSubscription!(
            context.subscription.providerSubscriptionId,
            scopedStableKey(providerChangeKey, "restore-cancellation"),
          );
        } catch (compensationError) {
          await this.billing.updateBillingSubscriptionChange(change.id, {
            state: scheduled ? "scheduled" : "awaiting_payment",
            errorMessage: "provider_outcome_unknown",
          });
          throw new AggregateError(
            [error, compensationError],
            "Plan change failed and the original subscription cancellation could not be restored",
          );
        }
      }
      await this.billing.updateBillingSubscriptionChange(change.id, {
        state: "failed",
        errorMessage: persistedDiagnosticSummary(failure, "subscription_change_failed"),
      });
      throw failure;
    }
    // A local write failure after provider acceptance must leave the change
    // open for webhook reconciliation rather than restoring cancellation.
    try {
      await this.billing.updateBillingSubscriptionChange(change.id, {
        state: scheduled ? "scheduled" : "awaiting_payment",
        providerOperationId,
      });
    } catch (error) {
      const settled = await this.billing.findBillingSubscriptionChange(
        context.subscription.provider,
        context.subscription.providerSubscriptionId,
        input.operationKey,
      );
      if (settled?.state === "applied") return this.replayPlanChange(settled, input);
      throw error;
    }
    return {
      success: true,
      pending: true,
      scheduled,
      effectiveAt,
      planId: context.targetOffer.plan,
      interval: context.targetInterval,
      intervalCount: context.targetOffer.billingInterval.count,
    };
  }

  async cancelScheduledPlanChange(input: {
    accountId: string;
    operationKey: string;
  }): Promise<{ success: true }> {
    requireStableKey(input.operationKey, "operationKey");
    const subscription = await this.billing.getActiveSubscription(input.accountId);
    if (!subscription) throw new CommerceResourceNotFoundError("No active subscription found");
    const change = await this.billing.getOpenBillingSubscriptionChange(
      subscription.provider,
      subscription.providerSubscriptionId,
    );
    if (!change || change.state !== "scheduled" || change.effective !== "renewal") {
      throw new CommerceResourceNotFoundError("No scheduled plan change found");
    }
    const provider = await this.providers.get(subscription.provider);
    if (!provider.cancelScheduledPlanChange) {
      throw new ProviderCapabilityNotSupportedError(provider.provider, "cancelScheduledPlanChange");
    }
    await provider.cancelScheduledPlanChange(
      subscription.providerSubscriptionId,
      change.providerOperationId,
      scopedStableKey(input.operationKey, "cancel-plan-change", [subscription.provider, change.id]),
    );
    await this.billing.updateBillingSubscriptionChange(change.id, {
      state: "canceled",
    });
    return { success: true };
  }

  async createPortalSession(input: PortalSessionInput): Promise<{ url: string }> {
    const subscription = await this.billing.getUserSubscription(input.accountId);
    const customer = await this.billing.getCustomerByUserId(
      input.accountId,
      subscription?.provider,
    );
    if (!customer?.providerCustomerId) {
      throw new CommerceResourceNotFoundError("No billing customer found");
    }
    if (input.purpose === "subscription") {
      if (!subscription?.providerSubscriptionId || subscription.provider !== customer.provider) {
        throw new CommerceResourceNotFoundError("No billing subscription found");
      }
      const provider = await this.providers.get(customer.provider);
      if (!provider.createSubscriptionPortalSession) {
        throw new ProviderCapabilityNotSupportedError(
          provider.provider,
          "createSubscriptionPortalSession",
        );
      }
      return provider.createSubscriptionPortalSession({
        customerId: customer.providerCustomerId,
        subscriptionId: subscription.providerSubscriptionId,
        returnUrl: input.returnUrl,
      });
    }
    const provider = await this.providers.get(customer.provider);
    if (input.purpose === "payment-method") {
      if (subscription?.providerSubscriptionId) {
        if (!provider.createUpdatePaymentMethodSession) {
          throw new ProviderCapabilityNotSupportedError(
            provider.provider,
            "createUpdatePaymentMethodSession",
          );
        }
        return provider.createUpdatePaymentMethodSession({
          customerId: customer.providerCustomerId,
          subscriptionId: subscription.providerSubscriptionId,
          returnUrl: input.returnUrl,
        });
      }
      if (!provider.createPaymentMethodSetupSession) {
        throw new ProviderCapabilityNotSupportedError(
          provider.provider,
          "createPaymentMethodSetupSession",
        );
      }
      return provider.createPaymentMethodSetupSession({
        customerId: customer.providerCustomerId,
        returnUrl: input.returnUrl,
        cancelUrl: input.cancelUrl,
      });
    }
    if (!provider.createCustomerPortalSession) {
      throw new ProviderCapabilityNotSupportedError(
        provider.provider,
        "createCustomerPortalSession",
      );
    }
    return provider.createCustomerPortalSession({
      customerId: customer.providerCustomerId,
      returnUrl: input.returnUrl,
    });
  }

  private preferences(accountId: string, current: BillingPreferences | null): BillingPreferences {
    return {
      userId: accountId,
      ...DEFAULT_PREFERENCES,
      ...(this.options.preferenceDefaults ?? {}),
      ...(current ?? {}),
    };
  }

  async updatePreferences(input: {
    accountId: string;
    patch: PreferencePatch;
  }): Promise<BillingPreferences> {
    const current = await this.billing.getUserPreferences(input.accountId);
    const next = {
      ...this.preferences(input.accountId, current),
      ...input.patch,
    };
    await this.billing.updateUserPreferences(next);
    return next;
  }

  private ledgerDocument(entry: LedgerEntry): BillingDocumentRef | null {
    const metadata = entry.metadata ?? {};
    const text = z.string();
    const normalizedProvider = text.safeParse(metadata.provider).data;
    const normalizedDocumentId =
      text.safeParse(metadata.provider_document_id).data ??
      text.safeParse(metadata.provider_invoice_id).data ??
      text.safeParse(metadata.provider_payment_id).data;
    if (!normalizedDocumentId) return null;
    return {
      kind: "ledger_entry",
      ledgerEntryId: entry.entryId,
      provider: normalizedProvider ?? null,
      providerDocumentId: normalizedDocumentId,
      createdAt: entry.createdAt,
      entryType: entry.entryType,
      amount: entry.amount,
    };
  }

  async getAccountOverview(accountId: string): Promise<AccountCommerceOverview> {
    let core;
    try {
      const [
        balance,
        available,
        bucketBalances,
        entitlement,
        allowance,
        subscription,
        prefs,
        config,
      ] = await Promise.all([
        this.credits.getBalance(accountId),
        this.credits.getAvailable(accountId),
        this.credits.getBucketBalances(accountId),
        this.credits.getUserPlan(accountId),
        this.credits.checkAllowance(accountId),
        this.billing.getUserSubscription(accountId),
        this.billing.getUserPreferences(accountId),
        this.activeConfig(),
      ]);
      core = {
        balance,
        available,
        bucketBalances,
        entitlement,
        allowance,
        subscription,
        preferences: this.preferences(accountId, prefs),
        config,
      };
    } catch (error) {
      throw new CoreBillingDataUnavailableError(undefined, error);
    }

    const pendingChange = core.subscription
      ? await this.billing.getOpenBillingSubscriptionChange(
          core.subscription.provider,
          core.subscription.providerSubscriptionId,
        )
      : null;
    const subscriptionSummary = this.accountSubscriptionSummary(
      accountId,
      core.subscription,
      core.entitlement,
      core.config,
      pendingChange,
    );
    const [transactionsResult, usageResult, invoicesResult] = await Promise.allSettled([
      this.credits.listLedgerEntries(accountId, { limit: 50 }),
      this.credits.listUsageCharges(accountId, {
        limit: 100,
        includeRecordOnly: false,
      }),
      this.billing.listBillingInvoices(accountId, { limit: 100 }),
    ]);
    const transactions =
      transactionsResult.status === "fulfilled"
        ? transactionsResult.value.items.filter((entry) => entry.entryType !== "usage")
        : [];
    const usage = usageResult.status === "fulfilled" ? usageResult.value.items : [];
    const invoices = invoicesResult.status === "fulfilled" ? invoicesResult.value.items : [];
    const documents: BillingDocumentRef[] = [
      ...invoices.flatMap((invoice) => {
        return [
          {
            kind: "provider_invoice" as const,
            provider: invoice.provider,
            providerDocumentId: invoice.providerInvoiceId,
            status: invoice.status,
            amountPaidMinor: invoice.amountPaidMinor,
            amountDueMinor: invoice.amountDueMinor,
            currency: invoice.currency,
            periodStart: invoice.periodStart,
            periodEnd: invoice.periodEnd,
          },
        ];
      }),
      ...transactions.flatMap((entry) => {
        const document = this.ledgerDocument(entry);
        return document ? [document] : [];
      }),
    ];

    let paymentMethods: PaymentMethodInfo[] = [];
    let paymentMethodsAvailable = true;
    let autoRecharge = null;
    let autoRechargeAvailable = true;
    try {
      const customer = await this.billing.getCustomerByUserId(
        accountId,
        core.subscription?.provider,
      );
      if (customer) {
        const provider = await this.providers.get(customer.provider);
        if (provider.listPaymentMethods) {
          paymentMethods = await provider.listPaymentMethods(customer.providerCustomerId);
        } else {
          paymentMethodsAvailable = false;
        }
        try {
          autoRecharge = await this.billing.autoRecharge.getStatus({
            userId: accountId,
            provider,
          });
        } catch (error) {
          autoRechargeAvailable = false;
          this.logger.warn("[CommerceService] auto-recharge overview unavailable", {
            accountId,
            error: error instanceof Error ? error.message : String(error),
          });
        }
      }
    } catch (error) {
      paymentMethodsAvailable = false;
      autoRechargeAvailable = false;
      this.logger.warn("[CommerceService] provider overview unavailable", {
        accountId,
        error: error instanceof Error ? error.message : String(error),
      });
    }

    const floor =
      core.entitlement.creditPolicy?.type === "credit_line"
        ? (core.entitlement.creditPolicy.creditLimit ?? new Decimal(0)).negated()
        : new Decimal(0);
    const allowanceRemaining = core.allowance?.allowanceRemaining ?? new Decimal(0);
    const spendOrder: CreditSpendSource[] = [
      ...(core.entitlement.allowance
        ? [
            {
              type: "allowance" as const,
              key: "allowance",
              label: "Plan allowance",
              priority: core.entitlement.allowance.priority,
            },
          ]
        : []),
      ...core.bucketBalances.buckets.map((bucket) => ({
        type: "bucket" as const,
        key: bucket.bucketKey,
        label: bucket.label,
        priority: bucket.priority,
      })),
    ].sort((left, right) => {
      const priority = left.priority - right.priority;
      if (priority !== 0) return priority;
      if (left.type !== right.type) return left.type === "allowance" ? -1 : 1;
      return left.key.localeCompare(right.key);
    });
    return {
      accountId,
      credits: {
        ledgerBalance: core.balance.balance,
        effectiveSpendableBalance: core.available.available.plus(allowanceRemaining).minus(floor),
        lifetimePurchases: core.balance.lifetimePurchased,
        allowance: {
          remaining: allowanceRemaining,
          limit: core.entitlement.allowance?.amount ?? null,
          periodStart: core.allowance?.periodStart ?? null,
          periodEnd: core.allowance?.periodEnd ?? null,
        },
        buckets: core.bucketBalances.buckets,
        bucketsByKey: Object.fromEntries(
          core.bucketBalances.buckets.map((bucket) => [bucket.bucketKey, bucket.balance]),
        ),
        spendOrder,
        display: core.config.credits.display ?? null,
      },
      entitlement: core.entitlement,
      subscriptionSummary,
      subscription: core.subscription,
      pendingChange,
      preferences: core.preferences,
      paymentMethods,
      documents,
      providerInvoices: invoices,
      transactions,
      usage,
      autoRecharge,
      availability: {
        paymentMethods: paymentMethodsAvailable,
        documents:
          invoicesResult.status === "fulfilled" && transactionsResult.status === "fulfilled",
        providerInvoices: invoicesResult.status === "fulfilled",
        transactions: transactionsResult.status === "fulfilled",
        usage: usageResult.status === "fulfilled",
        autoRecharge: autoRechargeAvailable,
      },
    };
  }

  async getInvoiceLink(input: GetInvoiceLinkInput): Promise<{ url: string }> {
    let providerName: string;
    let providerInvoiceId: string | null = null;
    let payment: {
      providerPaymentId: string;
      providerInvoiceId: string | null;
    } | null = null;
    if (input.document.kind === "provider_invoice") {
      const document = input.document;
      const owned = await this.billing.hasBillingInvoice(
        input.accountId,
        document.provider,
        document.providerDocumentId,
      );
      if (!owned) throw new CommerceResourceNotFoundError("Invoice not found");
      providerName = document.provider;
      providerInvoiceId = document.providerDocumentId;
      if (document.provider === "dodo") {
        payment = await this.billing.getOwnedBillingPaymentDocument(
          input.accountId,
          document.provider,
          document.providerDocumentId,
          document.providerDocumentId,
          { requireInvoiceLink: true },
        );
      }
    } else {
      const entry = await this.credits.getLedgerEntry(
        input.accountId,
        input.document.ledgerEntryId,
      );
      if (!entry) throw new CommerceResourceNotFoundError("Ledger entry not found");
      const owned = this.ledgerDocument(entry);
      if (!owned?.provider || !owned.providerDocumentId) {
        throw new CommerceResourceNotFoundError(
          "No provider document is associated with the ledger entry",
        );
      }
      const metadataPaymentId = z
        .string()
        .min(1)
        .safeParse(entry.metadata?.provider_payment_id).data;
      const paymentId = metadataPaymentId ?? owned.providerDocumentId;
      const invoiceOwned = await this.billing.hasBillingInvoice(
        input.accountId,
        owned.provider,
        owned.providerDocumentId,
      );
      if (invoiceOwned && owned.provider === "dodo") {
        payment = await this.billing.getOwnedBillingPaymentDocument(
          input.accountId,
          owned.provider,
          paymentId,
          owned.providerDocumentId,
          { requireInvoiceLink: true },
        );
      } else if (!invoiceOwned || metadataPaymentId) {
        payment = await this.billing.getOwnedBillingPaymentDocument(
          input.accountId,
          owned.provider,
          paymentId,
          owned.providerDocumentId,
        );
      }
      if (!invoiceOwned && !payment) throw new CommerceResourceNotFoundError("Invoice not found");
      providerName = owned.provider;
      providerInvoiceId = invoiceOwned
        ? owned.providerDocumentId
        : (payment?.providerInvoiceId ?? null);
    }
    const provider = await this.providers.get(providerName);
    if (!provider.getInvoiceUrl) {
      throw new ProviderCapabilityNotSupportedError(provider.provider, "getInvoiceUrl");
    }
    const result = await provider.getInvoiceUrl({
      providerInvoiceId,
      providerPaymentId: payment?.providerPaymentId ?? null,
    });
    if (!result) throw new CommerceResourceNotFoundError("No invoice URL is available");
    return result;
  }

  async handleWebhook(input: CommerceWebhookInput): Promise<CommerceWebhookResult> {
    const provider = await this.providers.select({ requested: input.provider });
    const result = await provider.handleWebhook({
      rawBody: input.rawBody,
      headers: input.headers,
    });
    return {
      received: result.received,
      retryable: result.retryable,
      provider: result.provider,
      eventId: result.eventId,
      eventType: result.eventType,
    };
  }
}

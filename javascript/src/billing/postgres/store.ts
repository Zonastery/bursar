import { PricingDecimal } from "../../pricing-decimal.js";
import { Decimal } from "decimal.js";
import { z } from "zod";
import type { JsonObject, PostgresValue } from "../../shared/json.js";
import type {
  BillingAutoRechargeAttempt,
  BillingAutoRechargeProfile,
  BillingCreditPostingResult,
  BillingCustomerRecord,
  BillingEventClaim,
  BillingOfferResult,
  BillingPaymentRecord,
  BillingPreferences,
  BillingSubscriptionChange,
  BillingSubscriptionChangeInput,
  BillingSubscriptionState,
  BillingSubscriptionStatus,
  SubscriptionEntitlementOutcome,
  CheckoutIntent,
  BillingTopupResult,
  ListBillingInvoicesOptions,
} from "../types/index.js";
import { BillingStore } from "../billing-store.js";
import type {
  AutoRechargeAttemptClaim,
  AutoRechargeAttemptUpdate,
  AutoRechargeProviderPaymentUpdate,
  BillingCreditGrantCreate,
  BillingDisputeUpsert,
  BillingInvoiceUpsert,
  BillingPaymentUpsert,
  BillingRefundUpsert,
  BillingSubscriptionChangeUpdate,
  BillingSubscriptionConflictCreate,
  CheckoutIntentCreate,
  CheckoutIntentUpdate,
} from "../contracts.js";
import type { QueryFn } from "../../shared/postgres-types.js";
import {
  PostgresClient,
  normalizeTenantId,
  type PostgresConnectionOptions,
  type PostgresPool,
  type PostgresPoolConstructor,
} from "../../shared/postgres-client.js";
import {
  normalizeProviderEnvironment,
  type ProviderEnvironment,
} from "../../providers/environment.js";
import { StoreClosedError, StoreError } from "../../errors.js";
import { optionalBoundedDiagnosticMessage } from "../../shared/diagnostics.js";
import { requireStableKey } from "../../shared/idempotency.js";
import {
  optionalRecordRow,
  pgBoolean,
  postgresUuid,
  requireRecordRow,
  requireResultField,
  safeParse,
} from "../../shared/postgres-validation.js";
import { BillingOfferRepository, type BillingOfferRow } from "./repositories/offer.js";
import { BillingTopupRepository, type BillingTopupRow } from "./repositories/topup.js";
import { BillingCustomerRepository } from "./repositories/customer.js";
import {
  BillingSubscriptionRepository,
  type SubscriptionRow,
} from "./repositories/subscription.js";
import { BillingEventRepository } from "./repositories/event.js";
import { BillingPaymentRepository } from "./repositories/payment.js";
import { BillingRefundRepository } from "./repositories/refund.js";
import { BillingInvoiceRepository } from "./repositories/invoice.js";
import { BillingDisputeRepository } from "./repositories/dispute.js";
import { BillingPreferencesRepository } from "./repositories/preferences.js";
import { BillingAutoRechargeRepository } from "./repositories/auto-recharge.js";
import { BillingSubscriptionChangeRepository } from "./repositories/subscription-change.js";

const PgSafeMinorUnitsSchema = z
  .union([z.string().regex(/^\d+$/), z.number().int().nonnegative().safe()])
  .transform(Number)
  .refine(Number.isSafeInteger, "minor-unit amount exceeds JavaScript's safe integer range");

const BillingCreditPostingRowSchema = z
  .object({
    ledger_entry_id: postgresUuid.nullable(),
    balance_after: z
      .union([z.string(), z.number(), z.instanceof(Decimal)])
      .nullable()
      .transform((value) => (value === null ? null : new PricingDecimal(value))),
    replayed: pgBoolean,
    error_code: z.string().min(1).nullable(),
  })
  .strict()
  .superRefine((row, ctx) => {
    if (row.error_code === null && (row.ledger_entry_id === null || row.balance_after === null)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: "successful posting requires ledger_entry_id and balance_after",
      });
    }
  });

const CheckoutIntentRowSchema = z
  .object({
    id: postgresUuid,
    subject_id: postgresUuid,
    provider: z.string().min(1),
    checkout_kind: z.enum(["subscription", "credit_topup"]),
    product_key: z.string().min(1),
    request_digest: z.instanceof(Uint8Array).refine((value) => value.byteLength === 32),
    status: z.enum(["open", "completed", "failed", "expired"]),
    provider_session_id: z.string().min(1).nullable(),
    provider_customer_id: z.string().min(1).nullable(),
    checkout_url: z.string().min(1).nullable(),
    expires_at: z.union([z.string().datetime({ offset: true }), z.date()]),
  })
  .strict();

function billingCreditPostingResult(
  rows: readonly PostgresValue[] | null | undefined,
  context: string,
): BillingCreditPostingResult {
  const raw = requireRecordRow(rows, context);
  const row = safeParse(
    BillingCreditPostingRowSchema,
    {
      ledger_entry_id: raw.ledger_entry_id,
      balance_after: raw.balance_after,
      replayed: raw.replayed,
      error_code: raw.error_code,
    },
    context,
    { indeterminate: true },
  );
  return {
    ledgerEntryId: row.ledger_entry_id,
    balanceAfter: row.balance_after,
    replayed: row.replayed,
    errorCode: row.error_code,
  };
}

export interface PostgresBillingStoreOptions extends Omit<
  PostgresConnectionOptions,
  "providerEnvironment"
> {
  /** PostgreSQL connection string or an application-owned pool. */
  postgres: PostgresPool | string;
  /** Tenant UUID bound to every store transaction. */
  tenantId: string;
  /** Explicit financial namespace; billing stores never guess live vs test. */
  providerEnvironment: ProviderEnvironment;
  /** Injectable `pg.Pool` constructor for custom runtimes and tests. */
  poolConstructor?: PostgresPoolConstructor;
  billingPayloadBackend?: "postgres" | "s3";
}

const transactionScope = Symbol("billing transaction scope");
type ScopedBillingOptions = PostgresBillingStoreOptions & {
  [transactionScope]?: { postgres: PostgresClient; query: QueryFn };
};

export class PostgresBillingStore extends BillingStore {
  readonly tenantId: string;
  private readonly postgres: PostgresClient;
  private readonly scoped: boolean;
  private readonly options: PostgresBillingStoreOptions;
  readonly providerEnvironment: ProviderEnvironment;

  private readonly queryFn: QueryFn;
  private readonly billingOffer: BillingOfferRepository;
  private readonly billingTopup: BillingTopupRepository;
  private readonly billingCustomer: BillingCustomerRepository;
  private readonly billingSubscription: BillingSubscriptionRepository;
  private readonly billingEvent: BillingEventRepository;
  private readonly billingPayment: BillingPaymentRepository;
  private readonly billingRefund: BillingRefundRepository;
  private readonly billingInvoice: BillingInvoiceRepository;
  private readonly billingDispute: BillingDisputeRepository;
  private readonly billingPreferences: BillingPreferencesRepository;
  private readonly billingAutoRecharge: BillingAutoRechargeRepository;
  private readonly billingSubscriptionChange: BillingSubscriptionChangeRepository;

  constructor(options: PostgresBillingStoreOptions) {
    super();
    // SAFETY: Only this module can attach the private transaction scope symbol.
    const scope = (options as ScopedBillingOptions)[transactionScope];
    this.options = { ...options };
    this.scoped = scope !== undefined;
    if (!z.object({}).safeParse(options).success) {
      throw new TypeError("PostgresBillingStore options are required");
    }
    if (!z.string().safeParse(options.postgres).success && options.poolConstructor !== undefined) {
      throw new TypeError("poolConstructor cannot be used with an existing PostgreSQL pool");
    }
    this.tenantId = normalizeTenantId(options.tenantId);
    this.providerEnvironment = normalizeProviderEnvironment(options.providerEnvironment);
    this.postgres =
      scope?.postgres ??
      new PostgresClient(options.postgres, {
        tenantId: this.tenantId,
        providerEnvironment: this.providerEnvironment,
        poolConstructor: options.poolConstructor,
        billingPayloadBackend: options.billingPayloadBackend,
        connectionTimeoutMs: options.connectionTimeoutMs,
        statementTimeoutMs: options.statementTimeoutMs,
        idleTransactionTimeoutMs: options.idleTransactionTimeoutMs,
        idleTimeoutMs: options.idleTimeoutMs,
        maxConnections: options.maxConnections,
        applicationName: options.applicationName,
        onPoolError: options.onPoolError,
        instrumentation: options.instrumentation,
        closedError: () => new StoreClosedError("Billing store has been closed"),
      });
    this.queryFn = scope?.query ?? this.postgres.query;
    this.billingOffer = new BillingOfferRepository(this.queryFn);
    this.billingTopup = new BillingTopupRepository(this.queryFn);
    this.billingCustomer = new BillingCustomerRepository(this.queryFn);
    this.billingSubscription = new BillingSubscriptionRepository(this.queryFn);
    this.billingEvent = new BillingEventRepository(this.queryFn);
    this.billingPayment = new BillingPaymentRepository(this.queryFn);
    this.billingRefund = new BillingRefundRepository(this.queryFn);
    this.billingInvoice = new BillingInvoiceRepository(this.queryFn);
    this.billingDispute = new BillingDisputeRepository(this.queryFn);
    this.billingPreferences = new BillingPreferencesRepository(this.queryFn);
    this.billingAutoRecharge = new BillingAutoRechargeRepository(this.queryFn);
    this.billingSubscriptionChange = new BillingSubscriptionChangeRepository(this.queryFn);
  }

  override async withBillingEventTransaction<T>(
    action: (store: BillingStore) => Promise<T>,
  ): Promise<T> {
    if (this.scoped) throw new TypeError("Nested billing event transactions are not supported");
    return this.postgres.withTransaction(async (transactionQuery) => {
      let active = true;
      const queryFn: QueryFn = (text, params) => {
        if (!active) throw new StoreClosedError("Billing transaction has ended");
        return transactionQuery(text, params);
      };
      const options: ScopedBillingOptions = {
        ...this.options,
        [transactionScope]: { postgres: this.postgres, query: queryFn },
      };
      const scoped = new PostgresBillingStore(options);
      try {
        return await action(scoped);
      } finally {
        active = false;
      }
    });
  }

  override async observeBillingInvoiceOutcome(
    provider: string,
    invoiceId: string,
    outcome: "paid" | "failed",
  ): Promise<boolean> {
    const rows = await this.queryFn(
      "SELECT bursar.observe_billing_invoice_outcome($1, $2, $3) AS accepted",
      [provider, invoiceId, outcome],
    );
    return requireResultField(rows, "accepted", pgBoolean, "observeBillingInvoiceOutcome");
  }

  async close(): Promise<void> {
    if (this.scoped) throw new TypeError("Cannot close a scoped billing store");
    await this.postgres.close();
  }

  async createOrGetCheckoutIntent(input: CheckoutIntentCreate): Promise<CheckoutIntent> {
    const operationKey = requireStableKey(input.operationKey, "operationKey");
    if (!/^[0-9a-fA-F]{64}$/.test(input.requestDigest)) {
      throw new TypeError("requestDigest must be a 32-byte hex string");
    }
    const rows = await this.queryFn(
      `SELECT bursar.create_checkout_intent(
         $1::uuid, $2, $3, $4, $5, decode($6, 'hex'), $7::timestamptz, NULL, NULL, $8, $9::uuid, $10::uuid, $11
       ) AS id`,
      [
        input.subjectId,
        input.provider,
        operationKey,
        input.checkoutKind,
        input.productKey,
        input.requestDigest,
        input.expiresAt,
        input.region ?? null,
        input.expectedRevisionId ?? null,
        input.accountId ?? input.subjectId,
        input.providerCustomerId ?? null,
      ],
    );
    const id = requireResultField(
      rows,
      "id",
      postgresUuid,
      "PostgresBillingStore.createOrGetCheckoutIntent",
    );
    const intent = await this.getCheckoutIntent(id, input.subjectId);
    if (!intent) {
      throw new StoreError("checkout intent could not be read after creation", {
        indeterminate: true,
        details: { checkoutIntentId: id },
      });
    }
    return intent;
  }

  async updateCheckoutIntent(id: string, update: CheckoutIntentUpdate): Promise<void> {
    const rows = await this.queryFn(
      `SELECT bursar.advance_checkout_intent($1::uuid, $2, $3, $4, $5, $6::uuid) AS advanced`,
      [
        id,
        update.status ?? null,
        update.providerSessionId ?? null,
        update.checkoutUrl ?? null,
        update.expectedOwner?.provider ?? null,
        update.expectedOwner?.accountId ?? null,
      ],
    );
    if (
      !requireResultField(rows, "advanced", pgBoolean, "PostgresBillingStore.updateCheckoutIntent")
    ) {
      throw new StoreError(`checkout intent transition rejected: ${id}`, {
        details: { checkoutIntentId: id },
      });
    }
  }

  override async findCheckoutIntent(
    subjectId: string,
    operationKey: string,
    provider?: string,
  ): Promise<{ intent: CheckoutIntent; catalog: JsonObject } | null> {
    const rows = await this.queryFn("SELECT * FROM bursar.find_checkout_intent($1::uuid, $2, $3)", [
      subjectId,
      operationKey,
      provider ?? null,
    ]);
    if (rows.length === 0) return null;
    if (rows.length !== 1)
      throw new StoreError("checkout operation key matches multiple providers");
    const row = rows[0]!;
    const id = safeParse(postgresUuid, row.intent_id, "findCheckoutIntent.id");
    const catalog = safeParse(
      z.record(z.string(), z.json()),
      row.source_document,
      "findCheckoutIntent.catalog",
    );
    const intent = await this.getCheckoutIntent(id, subjectId);
    if (!intent) throw new StoreError("checkout intent disappeared");
    return { intent, catalog };
  }

  async getCheckoutIntent(id: string, subjectId: string): Promise<CheckoutIntent | null> {
    const rows = await this.queryFn(
      `SELECT * FROM bursar.get_checkout_intent($1::uuid, $2::uuid)`,
      [id, subjectId],
    );
    if (rows.length === 0) return null;
    if (rows.length !== 1) {
      throw new StoreError("getCheckoutIntent: expected at most one row", {
        details: { rowCount: rows.length, checkoutIntentId: id },
      });
    }
    const row = rows[0];
    if (!row) throw new StoreError("getCheckoutIntent: expected one row");
    return this.rowToCheckoutIntent(
      safeParse(
        CheckoutIntentRowSchema,
        {
          id: row.id,
          subject_id: row.subject_id,
          provider: row.provider,
          checkout_kind: row.checkout_kind,
          product_key: row.product_key,
          request_digest: row.request_digest,
          status: row.status,
          provider_session_id: row.provider_session_id,
          provider_customer_id: row.provider_customer_id,
          checkout_url: row.checkout_url,
          expires_at: row.expires_at,
        },
        "PostgresBillingStore.getCheckoutIntent",
      ),
    );
  }

  private rowToCheckoutIntent(row: z.infer<typeof CheckoutIntentRowSchema>): CheckoutIntent {
    return {
      id: row.id,
      subjectId: row.subject_id,
      provider: row.provider,
      checkoutKind: row.checkout_kind,
      productKey: row.product_key,
      requestDigest: Buffer.from(row.request_digest).toString("hex"),
      status: row.status,
      providerSessionId: row.provider_session_id,
      providerCustomerId: row.provider_customer_id,
      checkoutUrl: row.checkout_url,
      expiresAt: row.expires_at instanceof Date ? row.expires_at.toISOString() : row.expires_at,
    };
  }

  private rowToOffer(row: BillingOfferRow | null): BillingOfferResult | null {
    if (!row) return null;
    return {
      offerId: row.id,
      offerKey: row.offerKey,
      planId: row.planId,
      plan: row.plan,
      interval: row.interval,
      intervalCount: row.intervalCount,
      grant:
        row.grantCredits === null
          ? null
          : {
              mode: "cycle_grant",
              credits: row.grantCredits,
              bucket: row.grantBucket,
              replacePrior: row.grantReplacePrior,
            },
    };
  }

  async resolveBillingOffer(
    provider: string,
    productId?: string | null,
    priceId?: string | null,
    checkout?: {
      accountId: string;
      intentId: string;
      lookupKey?: string | null;
    },
  ): Promise<BillingOfferResult | null> {
    const r = await this.billingOffer.resolveByPrice(
      provider,
      priceId ?? null,
      productId ?? null,
      checkout,
    );
    return this.rowToOffer(r);
  }

  async resolveBillingOfferByLookup(
    provider: string,
    lookupKey: string,
  ): Promise<BillingOfferResult | null> {
    const r = await this.billingOffer.resolveByLookup(provider, lookupKey);
    return this.rowToOffer(r);
  }

  async claimBillingEvent(
    provider: string,
    eventId: string,
    eventType: string,
    envelope?: JsonObject,
  ): Promise<BillingEventClaim> {
    const result = await this.billingEvent.claim(
      provider,
      eventId,
      eventType,
      JSON.stringify(envelope ?? { eventType }),
    );
    if (result.status === "claimed") {
      if (result.claim_token === null || result.event_id === null) {
        throw new StoreError("Billing event claim returned no claim identifiers", {
          details: { provider, eventId },
        });
      }
      return {
        status: "claimed" as const,
        claimToken: result.claim_token,
        billingEventId: result.event_id,
      };
    }
    if (result.status === "duplicate") return { status: "duplicate" as const };
    if (result.status === "busy") return { status: "busy" as const };
    if (result.status === "invalid_request") return { status: "invalid_request" as const };
    if (result.status === "idempotency_conflict" || result.status === "max_retries_exceeded") {
      if (result.event_id === null) {
        throw new StoreError("Billing event terminal claim returned no event identifier", {
          details: { provider, eventId, status: result.status },
        });
      }
      return { status: result.status, billingEventId: result.event_id };
    }
    throw new StoreError("Billing event claim returned an unsupported status", {
      details: { provider, eventId, status: result.status },
    });
  }

  async completeBillingEvent(
    provider: string,
    eventId: string,
    claimToken: string,
  ): Promise<boolean> {
    return this.billingEvent.complete(provider, eventId, claimToken);
  }

  async failBillingEvent(
    provider: string,
    eventId: string,
    claimToken: string,
    error?: string,
  ): Promise<boolean> {
    return this.billingEvent.fail(
      provider,
      eventId,
      claimToken,
      optionalBoundedDiagnosticMessage(error) ?? undefined,
    );
  }

  async upsertBillingCustomer(
    provider: string,
    providerCustomerId: string,
    userId: string,
    email?: string | null,
  ): Promise<void> {
    await this.billingCustomer.upsert(provider, providerCustomerId, userId, email ?? null);
  }

  async upsertBillingSubscription(state: BillingSubscriptionState): Promise<void> {
    await this.billingSubscription.upsert(state);
  }

  async getBillingCustomer(provider: string, providerCustomerId: string): Promise<string | null> {
    return this.billingCustomer.get(provider, providerCustomerId);
  }

  async getBillingSubscription(
    provider: string,
    providerSubscriptionId: string,
  ): Promise<BillingSubscriptionState | null> {
    const r = await this.billingSubscription.get(provider, providerSubscriptionId);
    if (!r) return null;
    return this.rowToSubscriptionState(r);
  }

  async createBillingSubscriptionChange(
    input: BillingSubscriptionChangeInput,
  ): Promise<BillingSubscriptionChange> {
    const subscription = await this.billingSubscription.get(
      input.provider,
      input.providerSubscriptionId,
    );
    if (!subscription?.id) {
      throw new StoreError("subscription change requires a persisted subscription", {
        retryable: true,
        details: {
          provider: input.provider,
          providerSubscriptionId: input.providerSubscriptionId,
        },
      });
    }
    return this.billingSubscriptionChange.create(subscription.id, input);
  }

  async findBillingSubscriptionChange(
    provider: string,
    subscriptionId: string,
    operationKey: string,
  ): Promise<BillingSubscriptionChange | null> {
    return this.billingSubscriptionChange.find(provider, subscriptionId, operationKey);
  }

  async getOpenBillingSubscriptionChange(
    provider: string,
    providerSubscriptionId: string,
  ): Promise<BillingSubscriptionChange | null> {
    return this.billingSubscriptionChange.getOpen(provider, providerSubscriptionId);
  }

  async listExpiredGraceSubscriptions(
    now: string,
    limit = 100,
  ): Promise<BillingSubscriptionState[]> {
    const rows = await this.billingSubscription.listExpiredGraceSubscriptions(now, limit);
    return rows.map((row) => this.rowToSubscriptionState(row));
  }

  async reconcileSubscriptionEntitlement(
    subjectId: string,
    subscriptionId: string,
    billingEventId: string,
    expectedStatus: BillingSubscriptionStatus,
    expectedProviderUpdatedAt: string,
    planAssignedAt: Date | string | null,
    applyEntitlement: boolean,
    reason: string,
  ): Promise<SubscriptionEntitlementOutcome> {
    return this.billingSubscription.reconcileEntitlement(
      subjectId,
      subscriptionId,
      billingEventId,
      expectedStatus,
      expectedProviderUpdatedAt,
      planAssignedAt,
      applyEntitlement,
      reason,
    );
  }

  async expireSubscriptionGracePeriod(
    subjectId: string,
    subscriptionId: string,
    expectedGraceEndsAt: string,
    expiredAt: string,
  ): Promise<boolean> {
    return this.billingSubscription.expireGracePeriod(
      subjectId,
      subscriptionId,
      expectedGraceEndsAt,
      expiredAt,
    );
  }

  async updateBillingSubscriptionChange(
    id: string,
    update: BillingSubscriptionChangeUpdate,
  ): Promise<void> {
    await this.billingSubscriptionChange.update(id, update);
  }

  async getUserSubscription(
    userId: string,
    statuses?: string[],
  ): Promise<BillingSubscriptionState | null> {
    const r = await this.billingSubscription.getUserSubscription(userId, statuses);
    if (!r) return null;
    return this.rowToSubscriptionState(r);
  }

  async getUserSubscriptions(userId: string): Promise<BillingSubscriptionState[]> {
    const rows = await this.billingSubscription.getUserSubscriptions(userId);
    return rows.map((r) => this.rowToSubscriptionState(r));
  }

  async recordSubscriptionConflict(input: BillingSubscriptionConflictCreate): Promise<void> {
    await this.billingSubscription.recordConflict(input);
  }

  private rowToTopup(r: BillingTopupRow | null): BillingTopupResult | null {
    if (!r) return null;
    const minAmountMinor = safeParse(
      PgSafeMinorUnitsSchema,
      r.amount_minor * r.min_quantity,
      "PostgresBillingStore.rowToTopup.minAmountMinor",
    );
    const maxAmountMinor = safeParse(
      PgSafeMinorUnitsSchema,
      r.amount_minor * r.max_quantity,
      "PostgresBillingStore.rowToTopup.maxAmountMinor",
    );
    return {
      topupId: r.id,
      topupKey: r.topup_key,
      creditsPerUnit: r.credits_per_unit,
      depositTo: r.bucket_key,
      amountMinor: r.amount_minor,
      taxBehavior: r.tax_behavior,
      currency: r.currency,
      minQuantity: r.min_quantity,
      maxQuantity: r.max_quantity,
      defaultQuantity: r.default_quantity,
      minAmountMinor,
      maxAmountMinor,
    };
  }

  async resolveCreditTopup(
    provider: string,
    productId?: string | null,
    priceId?: string | null,
    checkoutIntentId?: string | null,
    subjectId?: string | null,
    providerPaymentId?: string | null,
    rechargeAttemptId?: string | null,
    billingEventId?: string | null,
  ): Promise<BillingTopupResult | null> {
    const r = await this.billingTopup.resolveByPrice(
      provider,
      priceId ?? null,
      productId ?? null,
      checkoutIntentId,
      subjectId,
      providerPaymentId,
      rechargeAttemptId,
      billingEventId,
    );
    return this.rowToTopup(r);
  }

  async resolveCreditTopupByLookup(
    provider: string,
    lookupKey: string,
  ): Promise<BillingTopupResult | null> {
    const r = await this.billingTopup.resolveByLookup(provider, lookupKey);
    return this.rowToTopup(r);
  }

  async upsertBillingPayment(options: BillingPaymentUpsert): Promise<string> {
    return this.billingPayment.upsert(options);
  }

  async createBillingCreditGrant(input: BillingCreditGrantCreate): Promise<string> {
    const rows = await this.queryFn(
      "SELECT bursar.create_billing_credit_grant($1::uuid, $2::uuid, $3::uuid, $4, $5, $6::uuid) AS id",
      [
        input.paymentId ?? null,
        input.subscriptionId ?? null,
        input.topupId ?? null,
        input.configuredCredits.toString(),
        input.quantity,
        input.billingEventId ?? null,
      ],
    );
    return requireResultField(
      rows,
      "id",
      postgresUuid,
      "PostgresBillingStore.createBillingCreditGrant",
    );
  }

  async grantBillingCredit(
    grantId: string,
    idempotencyKey: string,
  ): Promise<BillingCreditPostingResult> {
    const rows = await this.queryFn("SELECT * FROM bursar.grant_billing_credit($1::uuid, $2)", [
      grantId,
      idempotencyKey,
    ]);
    return billingCreditPostingResult(rows, "PostgresBillingStore.grantBillingCredit");
  }

  async getBillingCreditGrantByPayment(paymentId: string): Promise<string | null> {
    const rows = await this.queryFn(
      `SELECT * FROM bursar.get_billing_credit_grant_by_payment($1::uuid)`,
      [paymentId],
    );
    const row = optionalRecordRow(rows, "PostgresBillingStore.getBillingCreditGrantByPayment");
    return row === null
      ? null
      : safeParse(postgresUuid, row.id, "PostgresBillingStore.getBillingCreditGrantByPayment.id");
  }

  async postBillingRefund(
    refundId: string,
    grantId: string,
    amountMinor: number,
    idempotencyKey: string,
  ): Promise<BillingCreditPostingResult> {
    const rows = await this.queryFn(
      "SELECT * FROM bursar.post_billing_refund($1::uuid, $2::uuid, $3, $4)",
      [refundId, grantId, amountMinor, idempotencyKey],
    );
    return billingCreditPostingResult(rows, "PostgresBillingStore.postBillingRefund");
  }

  async upsertBillingRefund(options: BillingRefundUpsert): Promise<string> {
    return this.billingRefund.upsert(
      options.provider,
      options.providerRefundId,
      options.providerPaymentId,
      options.userId,
      options.amountMinor,
      options.currency,
      options.reason ?? null,
      options.metadata ? JSON.stringify(options.metadata) : null,
      options.status,
      options.providerUpdatedAt,
    );
  }

  async upsertBillingInvoice(options: BillingInvoiceUpsert): Promise<void> {
    const subscription = options.providerSubscriptionId
      ? await this.billingSubscription.get(options.provider, options.providerSubscriptionId)
      : null;
    if (options.providerSubscriptionId && !subscription) {
      throw new StoreError("invoice subscription is not available", {
        retryable: true,
        details: {
          provider: options.provider,
          providerInvoiceId: options.providerInvoiceId,
          providerSubscriptionId: options.providerSubscriptionId ?? null,
        },
      });
    }
    await this.billingInvoice.upsert(
      options.userId,
      options.provider,
      options.providerInvoiceId,
      subscription?.id ? String(subscription.id) : null,
      options.status,
      options.amountDueMinor,
      options.amountPaidMinor,
      options.currency,
      options.periodStart ?? null,
      options.periodEnd ?? null,
      options.metadata ?? {},
      options.providerUpdatedAt,
    );
  }

  async listBillingInvoices(userId: string, options?: ListBillingInvoicesOptions) {
    return this.billingInvoice.listForUser(userId, options);
  }

  async hasBillingInvoice(userId: string, provider: string, providerInvoiceId: string) {
    return this.billingInvoice.hasForUser(userId, provider, providerInvoiceId);
  }

  async upsertBillingDispute(options: BillingDisputeUpsert): Promise<void> {
    const payment = await this.billingPayment.getForRefund(
      options.provider,
      options.providerPaymentId,
    );
    if (!payment?.id) {
      throw new StoreError("dispute payment is required", {
        retryable: true,
        details: {
          provider: options.provider,
          providerDisputeId: options.providerDisputeId,
          providerPaymentId: options.providerPaymentId ?? null,
        },
      });
    }
    await this.billingDispute.upsert(
      options.provider,
      options.providerDisputeId,
      String(payment.id),
      options.status,
      options.reason ?? null,
      options.metadata ?? {},
      options.providerUpdatedAt,
    );
  }

  async getBillingPayment(
    provider: string,
    providerPaymentId: string,
  ): Promise<BillingPaymentRecord | null> {
    const row = await this.billingPayment.getForRefund(provider, providerPaymentId);
    if (!row) return null;
    return {
      id: row.id,
      provider: row.provider,
      providerPaymentId: row.provider_payment_id,
      providerInvoiceId: row.provider_invoice_id,
      userId: row.subject_id,
      amountMinor: safeParse(
        PgSafeMinorUnitsSchema,
        row.amount_minor,
        "PostgresBillingStore.getBillingPayment.amountMinor",
      ),
      taxMinor: safeParse(
        PgSafeMinorUnitsSchema,
        row.tax_minor,
        "PostgresBillingStore.getBillingPayment.taxMinor",
      ),
      currency: row.currency,
      purpose: row.purpose,
      status: row.status,
      providerUpdatedAt:
        row.provider_updated_at instanceof Date
          ? row.provider_updated_at.toISOString()
          : row.provider_updated_at,
      metadata: row.metadata,
    };
  }

  private rowToSubscriptionState(r: SubscriptionRow): BillingSubscriptionState {
    return {
      cycleGrantCredits:
        r.cycle_grant_amount == null ? null : new PricingDecimal(r.cycle_grant_amount),
      subscriptionId: r.id,
      userId: r.user_id,
      provider: r.provider,
      providerSubscriptionId: r.provider_subscription_id,
      providerCustomerId: r.provider_customer_id,
      offerId: r.offer_id,
      offerKey: r.offer_key,
      planId: r.plan_id,
      plan: r.plan,
      status: r.status,
      currentPeriodStart: r.current_period_start,
      currentPeriodEnd: r.current_period_end,
      trialEnd: r.trial_end,
      cancelAt: r.cancel_at,
      endedAt: r.ended_at,
      graceEndsAt: r.grace_ends_at,
      graceExpiredAt: r.grace_expired_at,
      providerUpdatedAt: r.provider_updated_at,
      cancelAtPeriodEnd: r.cancel_at_period_end,
      interval: r.interval,
      intervalCount: r.interval_count,
      metadata: r.metadata,
    };
  }

  async getActiveCatalogRevision(): Promise<{
    id: string;
    config: JsonObject;
  } | null> {
    const rows = await this.queryFn("SELECT * FROM bursar.active_catalog_revision()", []);
    const row = optionalRecordRow(rows, "PostgresBillingStore.getActiveCatalogRevision");
    if (row === null) return null;
    return {
      id: safeParse(postgresUuid, row.id, "PostgresBillingStore.getActiveCatalogRevision.id"),
      config: safeParse(
        z.record(z.string(), z.json()),
        row.source_document,
        "PostgresBillingStore.getActiveCatalogRevision.config",
      ),
    };
  }

  async getActiveCatalogDocument(): Promise<JsonObject | null> {
    return (await this.getActiveCatalogRevision())?.config ?? null;
  }

  async pseudonymizeFinancialSubject(userId: string): Promise<boolean> {
    const rows = await this.queryFn(
      `SELECT bursar.pseudonymize_financial_subject($1::uuid) AS pseudonymized`,
      [userId],
    );
    return requireResultField(
      rows,
      "pseudonymized",
      pgBoolean,
      "PostgresBillingStore.pseudonymizeFinancialSubject",
    );
  }

  async getBillingPreferences(userId: string): Promise<BillingPreferences | null> {
    return this.billingPreferences.get(userId);
  }

  async upsertBillingPreferences(prefs: BillingPreferences): Promise<void> {
    await this.billingPreferences.upsert(prefs);
  }

  async getAutoRechargeProfile(userId: string): Promise<BillingAutoRechargeProfile | null> {
    return this.billingAutoRecharge.getProfile(userId);
  }

  async upsertAutoRechargeProfile(
    profile: BillingAutoRechargeProfile,
    options?: { resetCooldown?: boolean },
  ): Promise<void> {
    return this.billingAutoRecharge.upsertProfile(profile, options);
  }

  async resumeAutoRechargeProfile(profile: BillingAutoRechargeProfile): Promise<boolean> {
    return this.billingAutoRecharge.resumeProfile(profile);
  }

  async claimAutoRechargeAttempt(
    input: AutoRechargeAttemptClaim,
  ): Promise<BillingAutoRechargeAttempt | null> {
    return this.billingAutoRecharge.claimAttempt(input);
  }

  async updateAutoRechargeAttempt(input: AutoRechargeAttemptUpdate): Promise<void> {
    return this.billingAutoRecharge.updateAttempt(input);
  }

  async updateAutoRechargeAttemptByProviderPayment(
    input: AutoRechargeProviderPaymentUpdate,
  ): Promise<boolean> {
    return this.billingAutoRecharge.updateAttemptByProviderPayment(input);
  }

  async getAutoRechargeOperationalWindow(userId: string): Promise<{
    maxRecharges: number;
    windowStart: string;
    windowEnd: string;
    count: number;
  } | null> {
    return this.billingAutoRecharge.operationalWindow(userId);
  }

  async countAutoRechargeAttempts(userId: string, since: string | Date): Promise<number> {
    return this.billingAutoRecharge.countAttempts(userId, since);
  }

  async getBillingCustomerByUserId(
    userId: string,
    provider?: string | null,
  ): Promise<BillingCustomerRecord | null> {
    const result = await this.billingCustomer.getByUserId(userId, provider ?? null);
    if (!result) return null;
    return {
      provider: result.provider,
      providerCustomerId: result.providerCustomerId,
    };
  }
}

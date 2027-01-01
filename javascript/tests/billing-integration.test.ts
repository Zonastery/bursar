/**
 * Integration tests for PostgresBillingStore against a real Postgres.
 *
 * Mirrors Python test_billing_integration.py.
 */

import { describe, it, expect, beforeAll, beforeEach, afterAll, inject, vi } from "vitest";
import pg from "pg";
import { createHmac } from "node:crypto";
import DodoPayments from "dodopayments";
import { DodoProvider } from "../src/providers/dodo/provider.js";
import { handleDodoBillingEvent } from "../src/providers/dodo/event-mapper.js";
import { PostgresStore } from "../src/credits/postgres/store.js";
import { CreditsService } from "../src/credits/service.js";
import { PostgresBillingStore, BillingService, BillingEventType } from "../src/billing/index.js";
import type { BursarConfigData } from "../src/config.js";
import type {
  BillingEvent,
  BillingEventResult,
  BillingSubscriptionState,
} from "../src/billing/index.js";
import type { PaymentProvider } from "../src/providers/types.js";
import { TEST_TENANT_ID, applyMigrations, truncateBursarTables } from "./helpers/bootstrap.js";
import { dodoEventId, mapDodoEvent } from "./helpers/dodo-fixtures.js";

const DATABASE_URL = inject("DATABASE_URL");

const USER_ID = "00000000-0000-0000-0000-000000000001";
const USER_ID2 = "00000000-0000-0000-0000-000000000002";
const USER_ID3 = "00000000-0000-0000-0000-000000000003";
const USER_ID4 = "00000000-0000-0000-0000-000000000004";
const USER_ID5 = "00000000-0000-0000-0000-000000000005";
const PROVIDER = "stripe";
const CUSTOMER_ID = "cus_test123";
const CUSTOMER_ID2 = "cus_test456";
const SUB_ID = "sub_test789";
const SUB_ID2 = "sub_test012";
const PRODUCT_ID = "prod_monthly";
const PRICE_ID = "price_monthly_1000";
const PRICE_ID_TOPUP = "price_topup_credits";
const EVENT_ID = "evt_test_001";
const DODO_PRODUCT_ID = "prod_dodo_monthly";
const TEST_INSTANT = "2025-01-01T00:00:00.000Z";

const PRICING_DICT = {
  version: 1,
  catalog: { default_plan: "free" },
  pricing: {
    operations: {
      inference: {
        measures: { tokens: { unit: "token" } },
        dimensions: {},
      },
    },
    rate_cards: {
      standard: {
        operations: {
          inference: {
            rules: [],
            charge: {
              type: "per_unit",
              measure: "tokens",
              rate: "1",
            },
          },
        },
      },
    },
  },
  credits: {
    buckets: {
      purchased: {
        priority: 10,
        expiry: { type: "never" },
      },
    },
    default_bucket: "purchased",
  },
  plans: {
    free: {
      display_name: "Free",
      rank: 0,
      rate_card: "standard",
      credit_allowance: {
        amount: "1000",
        priority: 5,
        window: {
          type: "calendar",
          unit: "month",
          count: 1,
          timezone: "UTC",
        },
      },
    },
    pro: {
      display_name: "Pro",
      rank: 1,
      rate_card: "standard",
      credit_allowance: {
        amount: "100000",
        priority: 5,
        window: {
          type: "calendar",
          unit: "month",
          count: 1,
          timezone: "UTC",
        },
      },
    },
    enterprise: {
      display_name: "Enterprise",
      rank: 2,
      rate_card: "standard",
      credit_allowance: {
        amount: "1000000",
        priority: 5,
        window: {
          type: "calendar",
          unit: "month",
          count: 1,
          timezone: "UTC",
        },
      },
    },
  },
  commerce: {
    providers: {
      stripe: { type: "stripe" },
      dodo: { type: "dodo" },
    },
    offers: {
      pro_monthly: {
        type: "subscription",
        display_name: "Pro Monthly",
        price: { amount_minor: 1000, currency: "USD" },
        providers: {
          stripe: {
            type: "stripe_price",
            price_id: "price_monthly_1000",
          },
          dodo: {
            type: "dodo_product",
            product_id: "prod_dodo_monthly",
          },
        },
        plan: "pro",
        billing_interval: { unit: "month", count: 1 },
      },
      enterprise_yearly: {
        type: "subscription",
        display_name: "Enterprise Yearly",
        price: { amount_minor: 10000, currency: "USD" },
        providers: {
          stripe: {
            type: "stripe_price",
            price_id: "price_yearly_10000",
          },
        },
        plan: "enterprise",
        billing_interval: { unit: "year", count: 1 },
      },
      cycle_grant_monthly: {
        type: "subscription",
        display_name: "Cycle Grant Monthly",
        price: { amount_minor: 5000, currency: "USD" },
        providers: {
          stripe: {
            type: "stripe_price",
            price_id: "price_cycle_grant_5000",
          },
        },
        plan: "pro",
        billing_interval: { unit: "month", count: 1 },
        cycle_grant: {
          amount: "5000",
          bucket: "purchased",
          renewal: "replace_previous",
          expiry: { type: "subscription_end" },
        },
      },
      standard_topup: {
        type: "topup",
        display_name: "Standard Top-up",
        price: { amount_minor: 1000, currency: "USD" },
        providers: {
          stripe: {
            type: "stripe_price",
            price_id: "price_topup_credits",
          },
        },
        credits_per_unit: "1000",
        bucket: "purchased",
        quantity: { minimum: 1, maximum: 100, default: 1 },
      },
    },
  },
} satisfies BursarConfigData;

async function waitForCheckpoint(
  checkpoint: Promise<void>,
  workers: Array<Promise<unknown>>,
  description: string,
): Promise<void> {
  let timeout: ReturnType<typeof setTimeout> | undefined;
  const expired = new Promise<never>((_, reject) => {
    timeout = setTimeout(() => reject(new Error(`Timed out waiting for ${description}`)), 5_000);
  });
  const premature = workers.map((worker) =>
    worker.then(
      (result) => {
        throw new Error(`Worker completed before ${description}: ${JSON.stringify(result)}`);
      },
      (cause: unknown) => {
        throw new Error(`Worker failed before ${description}`, { cause });
      },
    ),
  );
  try {
    await Promise.race([checkpoint, expired, ...premature]);
  } finally {
    if (timeout !== undefined) clearTimeout(timeout);
  }
}

async function makePgComponents(pool: pg.Pool) {
  const cs = new PostgresStore({
    postgres: pool,
    tenantId: TEST_TENANT_ID,
    providerEnvironment: "test",
  });
  const cm = new CreditsService(cs);
  await cm.catalog.publishAndActivate(PRICING_DICT);
  const bs = new PostgresBillingStore({
    postgres: pool,
    tenantId: TEST_TENANT_ID,
    providerEnvironment: "test",
  });
  const bm = new BillingService(bs, { provisioning: cm });
  return { cs, cm, bs, bm };
}

// ── PostgresBillingStore (requires real Postgres) ────────────────────────

describe.runIf(DATABASE_URL)("PostgresBillingStore integration", () => {
  let pool: pg.Pool;

  beforeAll(async () => {
    pool = new pg.Pool({ connectionString: DATABASE_URL!, max: 1 });
    await applyMigrations(pool);
    await truncateBursarTables(pool);
  }, 60000);

  beforeEach(async () => {
    await truncateBursarTables(pool);
  });

  afterAll(async () => {
    if (pool) await pool.end();
  });

  it("reads invoice history across microsecond and equal-time page boundaries", async () => {
    const { bs, bm } = await makePgComponents(pool);
    await bs.upsertBillingCustomer(PROVIDER, "cus_invoice_pages", USER_ID, null);
    const client = await pool.connect();
    try {
      await client.query("BEGIN");
      await client.query("SELECT set_config('bursar.tenant_id', $1, true)", [TEST_TENANT_ID]);
      await client.query("SELECT set_config('bursar.provider_environment', 'test', true)");
      await client.query(
        `
      INSERT INTO bursar.billing_invoices
        (subject_id, provider, provider_invoice_id, status, amount_due_minor,
         amount_paid_minor, currency, period_end, provider_updated_at)
      SELECT $1::uuid, $2, 'invoice-page-' || n, 'paid', 100, 100, 'USD',
        CASE WHEN n <= 101 THEN '2026-01-01T00:00:00.123456Z'::timestamptz
             ELSE '2026-01-01T00:00:00.123455Z'::timestamptz END,
        '2026-01-01T00:00:00Z'::timestamptz
      FROM generate_series(1, 103) n`,
        [USER_ID, PROVIDER],
      );
      await client.query("COMMIT");
    } catch (error) {
      await client.query("ROLLBACK");
      throw error;
    } finally {
      client.release();
    }
    const first = await bm.listBillingInvoices(USER_ID);
    expect(first.items).toHaveLength(100);
    expect(first.nextCursor).not.toBeNull();
    const second = await bm.listBillingInvoices(USER_ID, { cursor: first.nextCursor });
    const all = [...first.items, ...second.items];
    expect(all).toHaveLength(103);
    expect(second.nextCursor).toBeNull();
    expect(new Set(all.map((invoice) => invoice.providerInvoiceId)).size).toBe(103);
    expect((await bm.listBillingInvoices(USER_ID, { limit: 10 })).items).toEqual(all.slice(0, 10));
    expect(await bm.hasBillingInvoice(USER_ID, PROVIDER, "invoice-page-103")).toBe(true);
    expect(await bm.hasBillingInvoice(USER_ID2, PROVIDER, "invoice-page-103")).toBe(false);
    expect(await bm.hasBillingInvoice(USER_ID, "other", "invoice-page-103")).toBe(false);
  });

  // ── Sync + Resolve ───────────────────────────────────────────────────

  it("deduplicates Dodo deliveries using the webhook ID", async () => {
    const { bs, cm } = await makePgComponents(pool);
    const config = structuredClone(PRICING_DICT);
    Object.assign(config.commerce.offers.standard_topup.providers, {
      dodo: { type: "dodo_product", product_id: "prod_replay_topup" },
    });
    await cm.catalog.publishAndActivate(config);
    const callbacks: string[] = [];
    const bm = new BillingService(bs, {
      provisioning: cm,
      eventHandlers: {
        [BillingEventType.PAYMENT_SUCCEEDED]: async (event) => {
          callbacks.push(event.eventId);
        },
      },
    });
    const payload = {
      type: "payment.succeeded",
      timestamp: "2026-09-01T00:00:00.123400Z",
      data: {
        payment_id: "pay_legacy_fraction",
        product_id: "prod_replay_topup",
        total_amount: 1000,
        tax: 0,
        currency: "USD",
        settlement_amount: 1000,
        settlement_tax: 0,
        settlement_currency: "USD",
      },
    };
    const outcomes: BillingEventResult[] = [];
    const capture = {
      ingestBillingEvent: async (event: BillingEvent) => {
        const result = await bm.ingestBillingEvent(event);
        outcomes.push(result);
        return result;
      },
    };
    await handleDodoBillingEvent(payload, USER_ID, {}, capture, "msg_1");
    const before = await cm.getBalance(USER_ID);
    const ledgerBefore = await cm.listLedgerEntries(USER_ID, { limit: 20 });
    await handleDodoBillingEvent(payload, USER_ID, {}, capture, "msg_1");
    expect(outcomes).toMatchObject([
      { handled: true, action: "payment_succeeded" },
      { handled: true, action: "duplicate" },
    ]);
    expect(before.balance.toString()).toBe("1000");
    expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("1000");
    const ledgerAfter = await cm.listLedgerEntries(USER_ID, { limit: 20 });
    expect(ledgerBefore.items).toHaveLength(1);
    expect(ledgerAfter.items).toHaveLength(ledgerBefore.items.length);
    const counts = await pool.query(`SELECT
      (SELECT count(*)::int FROM bursar.billing_payments WHERE provider_payment_id = 'pay_legacy_fraction') payments,
      (SELECT count(*)::int FROM bursar.billing_credit_grants) grants,
      (SELECT count(*)::int FROM bursar.billing_invoices) invoices,
      (SELECT count(*)::int FROM bursar.billing_events WHERE provider = 'dodo') events`);
    expect(counts.rows[0]).toEqual({ payments: 1, grants: 1, invoices: 0, events: 1 });
    expect(callbacks).toEqual(["msg_1"]);
  });

  it("sync billing config round-trip", async () => {
    const { bs } = await makePgComponents(pool);
    const offer = await bs.resolveBillingOffer(PROVIDER, null, PRICE_ID);
    expect(offer).not.toBeNull();
    expect(offer!.offerKey).toBe("pro_monthly");
    expect(offer!.plan).toBe("pro");
  });

  it("sync billing config resolves the same offer by product id", async () => {
    const { bs } = await makePgComponents(pool);
    const offer = await bs.resolveBillingOffer("dodo", DODO_PRODUCT_ID, null);
    expect(offer).not.toBeNull();
    expect(offer!.offerKey).toBe("pro_monthly");
    expect(offer!.plan).toBe("pro");
  });

  it("sync topup config round-trip", async () => {
    const { bs } = await makePgComponents(pool);
    const topup = await bs.resolveCreditTopup(PROVIDER, null, PRICE_ID_TOPUP);
    expect(topup).not.toBeNull();
    expect(topup!.topupKey).toBe("standard_topup");
    expect(topup!.creditsPerUnit.toString()).toBe("1000");
  });

  it("unresolved offer returns null", async () => {
    const { bs } = await makePgComponents(pool);
    expect(await bs.resolveBillingOffer(PROVIDER, null, "nonexistent")).toBeNull();
  });

  it("resolve billing offer no match", async () => {
    const { bs } = await makePgComponents(pool);
    expect(await bs.resolveBillingOffer("nonexistent_provider", null, PRICE_ID)).toBeNull();
  });

  // ── Customer CRUD ────────────────────────────────────────────────────

  it("customer created roundtrip", async () => {
    const { bs } = await makePgComponents(pool);
    await bs.upsertBillingCustomer(PROVIDER, CUSTOMER_ID, USER_ID, "test@example.com");
    const uid = await bs.getBillingCustomer(PROVIDER, CUSTOMER_ID);
    expect(uid).toBe(USER_ID);
  });

  it("customer not found", async () => {
    const { bs } = await makePgComponents(pool);
    expect(await bs.getBillingCustomer(PROVIDER, "nonexistent_cus")).toBeNull();
  });

  it("customer identity cannot be rebound to another user", async () => {
    const { bs } = await makePgComponents(pool);
    await bs.upsertBillingCustomer(PROVIDER, CUSTOMER_ID, USER_ID);
    await expect(bs.upsertBillingCustomer(PROVIDER, CUSTOMER_ID, USER_ID2)).rejects.toMatchObject({
      code: "STORE_ERROR",
      details: { sqlState: "23505" },
    });
    expect(await bs.getBillingCustomer(PROVIDER, CUSTOMER_ID)).toBe(USER_ID);
  });

  it("multiple providers same customer id", async () => {
    const { bs } = await makePgComponents(pool);
    await bs.upsertBillingCustomer("stripe", CUSTOMER_ID, USER_ID);
    await bs.upsertBillingCustomer("dodo", CUSTOMER_ID, USER_ID2);
    expect(await bs.getBillingCustomer("stripe", CUSTOMER_ID)).toBe(USER_ID);
    expect(await bs.getBillingCustomer("dodo", CUSTOMER_ID)).toBe(USER_ID2);
  });

  // ── Subscription CRUD ────────────────────────────────────────────────

  it("subscription upsert and read", async () => {
    const { bs } = await makePgComponents(pool);
    const state: BillingSubscriptionState = {
      userId: USER_ID,
      provider: PROVIDER,
      providerSubscriptionId: SUB_ID,
      providerCustomerId: CUSTOMER_ID,
      offerKey: "pro_monthly",
      plan: "pro",
      status: "active",
      currentPeriodStart: "2025-01-01T00:00:00Z",
      currentPeriodEnd: "2025-02-01T00:00:00Z",
      providerUpdatedAt: "2025-01-01T00:00:00Z",
      cancelAtPeriodEnd: false,
    };
    await bs.upsertBillingSubscription(state);
    const result = await bs.getBillingSubscription(PROVIDER, SUB_ID);
    expect(result).not.toBeNull();
    expect(result!.userId).toBe(USER_ID);
    expect(result!.status).toBe("active");
    expect(result!.plan).toBe("pro");
  });

  it("subscription not found", async () => {
    const { bs } = await makePgComponents(pool);
    expect(await bs.getBillingSubscription(PROVIDER, "nonexistent_sub")).toBeNull();
  });

  it("round-trips precise subscription timestamps on an equal-time event", async () => {
    const { bs } = await makePgComponents(pool);
    await bs.upsertBillingSubscription({
      userId: USER_ID,
      provider: PROVIDER,
      providerSubscriptionId: SUB_ID,
      offerKey: "pro_monthly",
      status: "active",
      currentPeriodStart: "2025-01-01T00:00:00.123456Z",
      currentPeriodEnd: "2025-02-01T00:00:00.654321Z",
      providerUpdatedAt: "2025-01-01T00:00:00.333444Z",
      cancelAtPeriodEnd: false,
    });
    const stored = await bs.getBillingSubscription(PROVIDER, SUB_ID);
    expect(stored).toMatchObject({
      currentPeriodStart: "2025-01-01T00:00:00.123456Z",
      currentPeriodEnd: "2025-02-01T00:00:00.654321Z",
      providerUpdatedAt: "2025-01-01T00:00:00.333444Z",
    });
    await expect(bs.upsertBillingSubscription(stored!)).resolves.toBeUndefined();
  });

  it("subscription update", async () => {
    const { bs } = await makePgComponents(pool);
    await bs.upsertBillingSubscription({
      userId: USER_ID,
      provider: PROVIDER,
      providerSubscriptionId: SUB_ID,
      offerKey: "pro_monthly",
      status: "active",
      providerUpdatedAt: "2025-01-01T00:00:00Z",
      cancelAtPeriodEnd: false,
    });
    await bs.upsertBillingSubscription({
      userId: USER_ID,
      provider: PROVIDER,
      providerSubscriptionId: SUB_ID,
      offerKey: "pro_monthly",
      status: "canceled",
      providerUpdatedAt: "2025-01-02T00:00:00Z",
      cancelAtPeriodEnd: false,
    });
    const sub = await bs.getBillingSubscription(PROVIDER, SUB_ID);
    expect(sub!.status).toBe("canceled");
  });

  // ── Event idempotency ────────────────────────────────────────────────

  it("event idempotency", async () => {
    const { bm } = await makePgComponents(pool);
    const event: BillingEvent = {
      provider: PROVIDER,
      eventId: EVENT_ID,
      eventType: "customer.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      customer: { providerCustomerId: "cus_event_idempotency" },
    };
    const r1 = await bm.ingestBillingEvent(event);
    expect(r1.handled).toBe(true);
    const r2 = await bm.ingestBillingEvent(event);
    expect(r2.action).toBe("duplicate");
  });

  it("event claim complete fail cycle", async () => {
    const { bs } = await makePgComponents(pool);
    const c1 = await bs.claimBillingEvent(PROVIDER, "evt_claim_cycle", "test.event");
    expect(c1.status).toBe("claimed");
    if (c1.status !== "claimed") throw new Error("expected event claim token");
    const activeClaim = await bs.claimBillingEvent(PROVIDER, "evt_claim_cycle", "test.event");
    expect(activeClaim.status).toBe("busy");
    await bs.completeBillingEvent(PROVIDER, "evt_claim_cycle", c1.claimToken);
    const c2 = await bs.claimBillingEvent(PROVIDER, "evt_claim_cycle", "test.event");
    expect(c2.status).toBe("duplicate");
  });

  it("concurrent event claims admit one worker", async () => {
    const { bs } = await makePgComponents(pool);
    const workers = Array.from(
      { length: 12 },
      () => new pg.Pool({ connectionString: DATABASE_URL!, max: 1 }),
    );
    const ready = new Set<number>();
    let release!: () => void;
    const start = new Promise<void>((resolve) => {
      release = resolve;
    });
    try {
      const claims = await Promise.all(
        workers.map(async (worker, i) => {
          const local = new PostgresBillingStore({
            postgres: worker,
            tenantId: TEST_TENANT_ID,
            providerEnvironment: "test",
          });
          ready.add(i);
          if (ready.size === workers.length) release();
          await start;
          return local.claimBillingEvent(PROVIDER, "evt_concurrent_claim", "test.event");
        }),
      );
      expect(claims.filter((claim) => claim.status === "claimed")).toHaveLength(1);
      expect(claims.filter((claim) => claim.status === "busy")).toHaveLength(11);
      const winner = claims.find((claim) => claim.status === "claimed");
      if (winner?.status !== "claimed") throw new Error("expected one claim winner");
      await bs.completeBillingEvent(PROVIDER, "evt_concurrent_claim", winner.claimToken);
      expect(
        (await bs.claimBillingEvent(PROVIDER, "evt_concurrent_claim", "test.event")).status,
      ).toBe("duplicate");
    } finally {
      await Promise.all(workers.map((worker) => worker.end()));
    }
  }, 30000);

  it("event fail then reclaim", async () => {
    const { bs } = await makePgComponents(pool);
    const c1 = await bs.claimBillingEvent(PROVIDER, "evt_fail_retry", "test.event");
    expect(c1.status).toBe("claimed");
    if (c1.status !== "claimed") throw new Error("expected event claim token");
    await bs.failBillingEvent(PROVIDER, "evt_fail_retry", c1.claimToken, "retryable test failure");
    const c2 = await bs.claimBillingEvent(PROVIDER, "evt_fail_retry", "test.event");
    expect(c2.status).toBe("claimed");
  });

  it("rejects an invalid event claim without storing an event", async () => {
    const { bs } = await makePgComponents(pool);

    await expect(bs.claimBillingEvent(PROVIDER, "evt_invalid_claim", "")).resolves.toEqual({
      status: "invalid_request",
    });

    const result = await pool.query<{ event_count: number }>(
      `SELECT count(*)::integer AS event_count
       FROM bursar.billing_events
       WHERE tenant_id = $1::uuid
         AND provider = $2
         AND provider_environment = 'test'
         AND provider_event_id = $3`,
      [TEST_TENANT_ID, PROVIDER, "evt_invalid_claim"],
    );
    expect(result.rows[0]?.event_count).toBe(0);
  });

  it("deduplicates a completed event without comparing its envelope", async () => {
    const { bs } = await makePgComponents(pool);
    const eventId = "evt_claim_conflict";
    const first = await bs.claimBillingEvent(PROVIDER, eventId, "test.event", {
      amount: 100,
    });
    expect(first.status).toBe("claimed");
    if (first.status !== "claimed") throw new Error("expected initial event claim");
    await expect(bs.completeBillingEvent(PROVIDER, eventId, first.claimToken)).resolves.toBe(true);

    const conflict = await bs.claimBillingEvent(PROVIDER, eventId, "test.event", { amount: 200 });
    expect(conflict).toEqual({ status: "duplicate" });

    const result = await pool.query<{
      id: string;
      status: string;
      attempt_count: number;
      payload_count: number;
    }>(
      `SELECT event.id,
              event.status,
              event.attempt_count,
              (SELECT count(*)::integer
               FROM bursar.billing_event_payloads AS payload
               WHERE payload.event_id = event.id) AS payload_count
       FROM bursar.billing_events AS event
       WHERE event.tenant_id = $1::uuid
         AND event.provider = $2
         AND event.provider_environment = 'test'
         AND event.provider_event_id = $3`,
      [TEST_TENANT_ID, PROVIDER, eventId],
    );
    expect(result.rows).toEqual([
      {
        id: first.billingEventId,
        status: "completed",
        attempt_count: 1,
        payload_count: 1,
      },
    ]);
  });

  it("reclaims failed events without an attempt limit", async () => {
    const { bs } = await makePgComponents(pool);
    const eventId = "evt_claim_exhausted";
    const first = await bs.claimBillingEvent(PROVIDER, eventId, "test.event");
    expect(first.status).toBe("claimed");
    if (first.status !== "claimed") throw new Error("expected initial event claim");
    await expect(
      bs.failBillingEvent(PROVIDER, eventId, first.claimToken, "attempt 1"),
    ).resolves.toBe(true);

    for (let attempt = 2; attempt <= 3; attempt += 1) {
      const retry = await bs.claimBillingEvent(PROVIDER, eventId, "test.event");
      expect(retry.status).toBe("claimed");
      if (retry.status !== "claimed") throw new Error(`expected event retry ${attempt}`);
      expect(retry.billingEventId).toBe(first.billingEventId);
      await expect(
        bs.failBillingEvent(PROVIDER, eventId, retry.claimToken, `attempt ${attempt}`),
      ).resolves.toBe(true);
    }

    const fourth = await bs.claimBillingEvent(PROVIDER, eventId, "test.event");
    expect(fourth.status).toBe("claimed");
    if (fourth.status !== "claimed") throw new Error("expected fourth claim");
    expect(fourth.billingEventId).toBe(first.billingEventId);
    await expect(
      bs.failBillingEvent(PROVIDER, eventId, fourth.claimToken, "attempt 4"),
    ).resolves.toBe(true);

    const result = await pool.query<{
      id: string;
      status: string;
      attempt_count: number;
      payload_count: number;
    }>(
      `SELECT event.id,
              event.status,
              event.attempt_count,
              (SELECT count(*)::integer
               FROM bursar.billing_event_payloads AS payload
               WHERE payload.event_id = event.id) AS payload_count
       FROM bursar.billing_events AS event
       WHERE event.tenant_id = $1::uuid
         AND event.provider = $2
         AND event.provider_environment = 'test'
         AND event.provider_event_id = $3`,
      [TEST_TENANT_ID, PROVIDER, eventId],
    );
    expect(result.rows).toEqual([
      {
        id: first.billingEventId,
        status: "failed",
        attempt_count: 4,
        payload_count: 1,
      },
    ]);
  });

  // ── Topup credits ────────────────────────────────────────────────────

  // ── BillingService lifecycle ─────────────────────────────────────────

  it("subscription lifecycle full", async () => {
    const { cm, bm, bs } = await makePgComponents(pool);
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_customer_1",
      eventType: "customer.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      invoice: {
        providerInvoiceId: "in_unhandled",
        status: "draft",
        amountPaidMinor: 0,
        amountDueMinor: 0,
        currency: "USD",
      },
      customer: { providerCustomerId: CUSTOMER_ID },
    });
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_sub_create_1",
      eventType: "subscription.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      customer: { providerCustomerId: CUSTOMER_ID },
      subscription: {
        providerSubscriptionId: SUB_ID,
        status: "active",
        periodStart: "2025-06-01T00:00:00Z",
        periodEnd: "2025-07-01T00:00:00Z",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
        interval: "month",
        intervalCount: 1,
      },
    });
    const storedSub = await bs.getBillingSubscription(PROVIDER, SUB_ID);
    expect(storedSub).not.toBeNull();
    expect(storedSub!.currentPeriodStart).toBe("2025-06-01T00:00:00.000Z");
    expect(storedSub!.currentPeriodEnd).toBe("2025-07-01T00:00:00.000Z");
    expect(storedSub!.interval).toBe("month");
    expect(storedSub!.intervalCount).toBe(1);
    const plan = await cm.getUserPlan(USER_ID);
    expect(plan.planId).not.toBeNull();
    expect(plan.planAssignedAt).not.toBeNull();

    const cancelResult = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_sub_cancel_1",
      eventType: "subscription.canceled",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      customer: { providerCustomerId: CUSTOMER_ID },
      subscription: {
        providerSubscriptionId: SUB_ID,
        status: "canceled",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    expect(cancelResult).toEqual({
      handled: true,
      action: "subscription_canceled",
    });
    const plan2 = await cm.getUserPlan(USER_ID);
    expect(plan2.planKey).toBe("free");
  });

  it("resolves historical prices and preserves a manual override until the subscription changes plan", async () => {
    const { bs, cm, bm } = await makePgComponents(pool);
    const event = (eventId: string, occurredAt: string): BillingEvent => ({
      provider: PROVIDER,
      eventId,
      eventType: BillingEventType.SUBSCRIPTION_RENEWED,
      occurredAt,
      accountId: USER_ID4,
      subscription: {
        providerSubscriptionId: "sub_evolution",
        status: "active",
        refs: { priceId: PRICE_ID },
      },
    });
    expect(
      (await bm.ingestBillingEvent(event("evt_evolution_initial", "2026-08-20T10:00:00Z"))).handled,
    ).toBe(true);
    expect((await cm.getUserPlan(USER_ID4)).planKey).toBe("pro");
    await cm.setUserPlan(USER_ID4, "free");
    const revised = structuredClone(PRICING_DICT);
    revised.commerce.offers.pro_monthly.providers.stripe.price_id = "price_new_evolution";
    await cm.catalog.publishAndActivate(revised);
    expect((await bs.resolveBillingOffer(PROVIDER, null, PRICE_ID))?.offerKey).toBe("pro_monthly");
    expect(
      (await bm.ingestBillingEvent(event("evt_evolution_renewal", "2026-08-20T10:01:00Z"))).handled,
    ).toBe(true);
    expect((await cm.getUserPlan(USER_ID4)).planKey).toBe("free");
    revised.commerce.offers.pro_monthly.plan = "enterprise";
    await cm.catalog.publishAndActivate(revised);
    expect(
      (await bm.ingestBillingEvent(event("evt_evolution_changed", "2026-08-20T10:02:00Z"))).handled,
    ).toBe(true);
    expect((await cm.getUserPlan(USER_ID4)).planKey).toBe("enterprise");
  });

  it("fences stale terminal and positive subscription events", async () => {
    const { bs, cm, bm } = await makePgComponents(pool);
    const subscriptionId = "sub_stale_entitlement";

    const active = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_stale_entitlement_active",
      eventType: BillingEventType.SUBSCRIPTION_RENEWED,
      occurredAt: "2026-08-20T10:00:02.000Z",
      accountId: USER_ID4,
      subscription: {
        providerSubscriptionId: subscriptionId,
        status: "active",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    expect(active.action).toBe("subscription_renewed");
    expect((await cm.getUserPlan(USER_ID4)).planKey).toBe("pro");

    const staleCancel = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_stale_entitlement_cancel",
      eventType: BillingEventType.SUBSCRIPTION_CANCELED,
      occurredAt: "2026-08-20T10:00:01.000Z",
      accountId: USER_ID4,
      subscription: {
        providerSubscriptionId: subscriptionId,
        status: "canceled",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    expect(staleCancel.action).toBe("stale_subscription_event");
    expect((await cm.getUserPlan(USER_ID4)).planKey).toBe("pro");

    const canceled = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_current_entitlement_cancel",
      eventType: BillingEventType.SUBSCRIPTION_CANCELED,
      occurredAt: "2026-08-20T10:00:03.000Z",
      accountId: USER_ID4,
      subscription: {
        providerSubscriptionId: subscriptionId,
        status: "canceled",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    expect(canceled.action).toBe("subscription_canceled");
    expect((await cm.getUserPlan(USER_ID4)).planKey).toBe("free");

    const staleResume = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_stale_entitlement_resume",
      eventType: BillingEventType.SUBSCRIPTION_RESUMED,
      occurredAt: "2026-08-20T10:00:02.000Z",
      accountId: USER_ID4,
      subscription: {
        providerSubscriptionId: subscriptionId,
        status: "active",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    expect(staleResume.action).toBe("stale_subscription_event");
    expect((await cm.getUserPlan(USER_ID4)).planKey).toBe("free");
    expect((await bs.getBillingSubscription(PROVIDER, subscriptionId))?.status).toBe("canceled");
  });

  it("applies distinct equal-timestamp events while replaying the reconciled event", async () => {
    const { bs, cm } = await makePgComponents(pool);
    const timestamp = "2026-08-20T10:01:00.000Z";
    const subscriptionId = "sub_equal_timestamp";
    const callbacks: string[] = [];
    const bm = new BillingService(bs, {
      provisioning: cm,
      eventHandlers: {
        [BillingEventType.SUBSCRIPTION_RENEWED]: async (billingEvent) => {
          callbacks.push(billingEvent.eventId);
        },
      },
    });
    const renewal = (eventId: string): BillingEvent => ({
      provider: PROVIDER,
      eventId,
      eventType: BillingEventType.SUBSCRIPTION_RENEWED,
      occurredAt: timestamp,
      accountId: USER_ID5,
      subscription: {
        providerSubscriptionId: subscriptionId,
        status: "active",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });

    const first = await bm.ingestBillingEvent(renewal("evt_equal_timestamp_first"));
    const second = await bm.ingestBillingEvent(renewal("evt_equal_timestamp_second"));
    expect(first.action).toBe("subscription_renewed");
    expect(second.action).toBe("subscription_renewed");
    expect(callbacks).toEqual(["evt_equal_timestamp_first", "evt_equal_timestamp_second"]);

    const subscription = await bs.getBillingSubscription(PROVIDER, subscriptionId);
    expect(subscription?.subscriptionId).toBeTruthy();
    const eventRow = await pool.query<{ id: string }>(
      `SELECT id
         FROM bursar.billing_events
        WHERE tenant_id = $1::uuid
          AND provider = $2
          AND provider_environment = 'test'
          AND provider_event_id = $3`,
      [TEST_TENANT_ID, PROVIDER, "evt_equal_timestamp_second"],
    );
    expect(eventRow.rows).toHaveLength(1);
    await expect(
      bs.reconcileSubscriptionEntitlement(
        USER_ID5,
        subscription!.subscriptionId!,
        eventRow.rows[0]!.id,
        "active",
        timestamp,
        null,
        true,
        "subscription_active",
      ),
    ).resolves.toBe("applied");
  });

  it("handles an out-of-order same-second checkout with one cycle grant", async () => {
    const { bs, cm } = await makePgComponents(pool);
    const callbacks: string[] = [];
    const bm = new BillingService(bs, {
      provisioning: cm,
      eventHandlers: {
        [BillingEventType.SUBSCRIPTION_CREATED]: async (event) => {
          callbacks.push(event.eventId);
        },
        [BillingEventType.INVOICE_PAID]: async (event) => {
          callbacks.push(event.eventId);
        },
      },
    });
    const intent = await bs.createOrGetCheckoutIntent({
      subjectId: USER_ID,
      provider: PROVIDER,
      operationKey: "same-second-checkout",
      checkoutKind: "subscription",
      productKey: "cycle_grant_monthly",
      requestDigest: "34".repeat(32),
      expiresAt: new Date(Date.now() + 86_400_000).toISOString(),
    });
    const common = {
      provider: PROVIDER,
      occurredAt: "2026-08-19T10:00:00Z",
      accountId: USER_ID,
      metadata: { checkout_intent_id: intent.id },
      subscription: {
        providerSubscriptionId: "sub_same_second_checkout",
        status: "active" as const,
        refs: { priceId: "price_cycle_grant_5000" },
        periodStart: "2026-08-19T10:00:00Z",
        periodEnd: "2026-09-19T10:00:00Z",
      },
    };
    const events: BillingEvent[] = [
      {
        ...common,
        eventId: "evt_checkout_updated",
        eventType: BillingEventType.SUBSCRIPTION_UPDATED,
      },
      {
        ...common,
        eventId: "evt_checkout_paid",
        eventType: BillingEventType.INVOICE_PAID,
        invoice: {
          providerInvoiceId: "in_checkout_same_second",
          status: "paid",
          amountDueMinor: 5000,
          amountPaidMinor: 5000,
          currency: "USD",
          periodStart: common.subscription.periodStart,
          periodEnd: common.subscription.periodEnd,
        },
      },
      {
        ...common,
        eventId: "evt_checkout_created",
        eventType: BillingEventType.SUBSCRIPTION_CREATED,
        subscription: { ...common.subscription, status: "incomplete" },
      },
    ];
    for (const event of events) expect((await bm.ingestBillingEvent(event)).handled).toBe(true);
    expect(
      (await bs.getBillingSubscription(PROVIDER, common.subscription.providerSubscriptionId))
        ?.status,
    ).toBe("active");
    expect((await cm.getUserPlan(USER_ID)).planKey).toBe("pro");
    expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("5000");
    expect((await bs.getCheckoutIntent(intent.id, USER_ID))?.status).toBe("completed");
    expect(callbacks.sort()).toEqual(["evt_checkout_created", "evt_checkout_paid"]);
    const grants = await pool.query(
      "SELECT count(*)::int AS count FROM bursar.billing_credit_grants",
    );
    expect(grants.rows[0]?.count).toBe(1);
  });

  it.each([BillingEventType.SUBSCRIPTION_CREATED, BillingEventType.CHECKOUT_COMPLETED])(
    "completes checkout and fires a late %s callback but not a stale update",
    async (eventType) => {
      const { bs, cm } = await makePgComponents(pool);
      const callbacks: string[] = [];
      const bm = new BillingService(bs, {
        provisioning: cm,
        eventHandlers: {
          [eventType]: async (event: BillingEvent) => {
            callbacks.push(event.eventId);
          },
          [BillingEventType.SUBSCRIPTION_UPDATED]: async (event) => {
            callbacks.push(event.eventId);
          },
        },
      });
      const intent = await bs.createOrGetCheckoutIntent({
        subjectId: USER_ID,
        provider: PROVIDER,
        operationKey: "late-fact",
        checkoutKind: "subscription",
        productKey: "pro_monthly",
        requestDigest: "34".repeat(32),
        expiresAt: new Date(Date.now() + 86_400_000).toISOString(),
      });
      const update: BillingEvent = {
        provider: PROVIDER,
        eventId: "evt_late_new",
        eventType: BillingEventType.SUBSCRIPTION_UPDATED,
        occurredAt: "2026-08-19T10:00:01Z",
        accountId: USER_ID,
        subscription: {
          providerSubscriptionId: "sub_late_fact",
          status: "active",
          refs: { priceId: PRICE_ID },
        },
      };
      expect((await bm.ingestBillingEvent(update)).handled).toBe(true);
      expect(
        (
          await bm.ingestBillingEvent({
            ...update,
            eventId: "evt_late_fact",
            eventType,
            occurredAt: "2026-08-19T10:00:00Z",
            metadata: { checkout_intent_id: intent.id },
          })
        ).action,
      ).toBe("stale_subscription_event");
      expect(
        (
          await bm.ingestBillingEvent({
            ...update,
            eventId: "evt_late_update",
            occurredAt: "2026-08-19T10:00:00Z",
          })
        ).action,
      ).toBe("stale_subscription_event");
      expect((await bs.getCheckoutIntent(intent.id, USER_ID))?.status).toBe("completed");
      expect(callbacks).toEqual(["evt_late_new", "evt_late_fact"]);
    },
  );

  it("converges to the newer terminal state under concurrent webhook delivery", async () => {
    const { bs, cm } = await makePgComponents(pool);
    const subscriptionId = "sub_concurrent_entitlement";
    const localPools = [
      new pg.Pool({ connectionString: DATABASE_URL!, max: 1 }),
      new pg.Pool({ connectionString: DATABASE_URL!, max: 1 }),
    ];
    const provisioning = {
      getUserPlan: vi.fn().mockResolvedValue(null),
      setUserPlan: vi.fn().mockResolvedValue(undefined),
      unsetUserPlan: vi.fn().mockResolvedValue(undefined),
    };
    try {
      const stores = localPools.map(
        (postgres) =>
          new PostgresBillingStore({
            postgres,
            tenantId: TEST_TENANT_ID,
            providerEnvironment: "test",
          }),
      );
      const services = stores.map(
        (billingStore) => new BillingService(billingStore, { provisioning }),
      );
      const [older, newer] = await Promise.all([
        services[0]!.ingestBillingEvent({
          provider: PROVIDER,
          eventId: "evt_concurrent_entitlement_active",
          eventType: BillingEventType.SUBSCRIPTION_RENEWED,
          occurredAt: "2026-08-20T10:02:00.000Z",
          accountId: USER_ID4,
          subscription: {
            providerSubscriptionId: subscriptionId,
            status: "active",
            refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
          },
        }),
        services[1]!.ingestBillingEvent({
          provider: PROVIDER,
          eventId: "evt_concurrent_entitlement_canceled",
          eventType: BillingEventType.SUBSCRIPTION_CANCELED,
          occurredAt: "2026-08-20T10:02:01.000Z",
          accountId: USER_ID4,
          subscription: {
            providerSubscriptionId: subscriptionId,
            status: "canceled",
            refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
          },
        }),
      ]);
      expect(older.handled).toBe(true);
      expect(newer.handled).toBe(true);
    } finally {
      await Promise.all(localPools.map((localPool) => localPool.end()));
    }

    expect((await bs.getBillingSubscription(PROVIDER, subscriptionId))?.status).toBe("canceled");
    const plan = await cm.getUserPlan(USER_ID4);
    // A cancellation that follows an applied active event assigns the catalog's
    // free end plan. If it wins first, no account or assignment is created.
    expect([null, "free"]).toContain(plan.planKey);
    expect(plan.subscriptionId).toBeNull();
  });

  it.each([
    ["stripe", "failure", false],
    ["stripe", "success", false],
    ["dodo", "failure", false],
    ["dodo", "success", false],
    ["stripe", "failure", true],
    ["stripe", "success", true],
    ["dodo", "failure", true],
    ["dodo", "success", true],
  ] as const)(
    "serializes %s payment and downstream state when %s reaches the database first (older success: %s)",
    async (provider, first, olderSuccess) => {
      const { bs, cm } = await makePgComponents(pool);
      const workerPool = new pg.Pool({
        connectionString: DATABASE_URL!,
        max: 4,
        application_name: "bursar_payment_race",
        options:
          "-c statement_timeout=10000 -c lock_timeout=10000 -c idle_in_transaction_session_timeout=10000",
      });
      const workerStore = new PostgresBillingStore({
        postgres: workerPool,
        tenantId: TEST_TENANT_ID,
        providerEnvironment: "test",
      });
      const service = new BillingService(workerStore, { provisioning: cm });
      const intent = await bs.createOrGetCheckoutIntent({
        subjectId: USER_ID,
        provider,
        operationKey: "concurrent-payment-checkout",
        checkoutKind: "subscription",
        productKey: "pro_monthly",
        requestDigest: "33".repeat(32),
        expiresAt: new Date(Date.now() + 86_400_000).toISOString(),
      });
      if (provider === "dodo") {
        const lifecycle = await service.ingestBillingEvent({
          provider,
          eventId: "evt_concurrent_subscription_created",
          eventType: BillingEventType.SUBSCRIPTION_CREATED,
          occurredAt: "2026-08-20T10:01:00.000Z",
          accountId: USER_ID,
          metadata: {},
          subscription: {
            providerSubscriptionId: "sub_concurrent_payment",
            status: "active",
            periodStart: "2026-08-20T10:01:00.000Z",
            periodEnd: "2026-09-20T10:01:00.000Z",
            refs: { productId: DODO_PRODUCT_ID },
          },
        });
        expect(lifecycle.handled).toBe(true);
      }
      const event = (kind: "failure" | "success"): BillingEvent => ({
        provider,
        eventId: `evt_concurrent_payment_${kind}`,
        eventType: kind === "failure" ? "payment.failed" : "payment.succeeded",
        occurredAt:
          kind === "success" && olderSuccess
            ? "2026-08-20T10:01:59.000Z"
            : "2026-08-20T10:02:00.000Z",
        accountId: USER_ID,
        metadata: { checkout_intent_id: intent.id },
        payment: {
          providerPaymentId: "pay_concurrent_subscription",
          amountMinor: 1000,
          taxMinor: 0,
          currency: "USD",
          purpose: "subscription",
          status: kind === "failure" ? "failed" : "succeeded",
        },
        subscription: {
          providerSubscriptionId: "sub_concurrent_payment",
          status: "active",
          refs: provider === "stripe" ? { priceId: PRICE_ID } : { productId: DODO_PRODUCT_ID },
        },
      });
      let release!: () => void;
      let firstReady!: () => void;
      let secondStarted!: () => void;
      const gate = new Promise<void>((resolve) => {
        release = resolve;
      });
      const ready = new Promise<void>((resolve) => {
        firstReady = resolve;
      });
      const started = new Promise<void>((resolve) => {
        secondStarted = resolve;
      });
      const originalUpsert = PostgresBillingStore.prototype.upsertBillingPayment;
      const originalRead = PostgresBillingStore.prototype.getBillingPayment;
      const upsert = vi
        .spyOn(PostgresBillingStore.prototype, "upsertBillingPayment")
        .mockImplementation(async function (this: PostgresBillingStore, state) {
          const kind = state.status === "succeeded" ? "success" : "failure";
          if (kind !== first) secondStarted();
          const result = await originalUpsert.call(this, state);
          if (kind === first && first === "success") {
            firstReady();
            await gate;
          }
          return result;
        });
      const read = vi
        .spyOn(PostgresBillingStore.prototype, "getBillingPayment")
        .mockImplementation(async function (this: PostgresBillingStore, provider, paymentId) {
          const result = await originalRead.call(this, provider, paymentId);
          if (first === "failure" && result?.status === "failed") {
            firstReady();
            await gate;
          }
          return result;
        });
      try {
        const firstResult = service.ingestBillingEvent(event(first));
        await waitForCheckpoint(ready, [firstResult], "the first payment checkpoint");
        const secondResult = service.ingestBillingEvent(
          event(first === "failure" ? "success" : "failure"),
        );
        await waitForCheckpoint(
          started,
          [firstResult, secondResult],
          "the second payment checkpoint",
        );
        const deadline = performance.now() + 5_000;
        let blocked = false;
        while (!blocked && performance.now() < deadline) {
          const observation = await pool.query<{ blocked: boolean }>(
            `SELECT EXISTS (
               SELECT 1 FROM pg_stat_activity
               WHERE application_name = 'bursar_payment_race'
                 AND cardinality(pg_blocking_pids(pid)) > 0
             ) AS blocked`,
          );
          blocked = observation.rows[0]!.blocked;
        }
        expect(blocked).toBe(true);
        const visiblePayment = await pool.query(
          "SELECT status FROM bursar.billing_payments WHERE provider_payment_id = $1",
          ["pay_concurrent_subscription"],
        );
        expect(visiblePayment.rows).toEqual([]);
        release();
        const results = await Promise.all([firstResult, secondResult]);
        expect(
          results.every((result) => result.handled),
          JSON.stringify(results),
        ).toBe(true);
      } finally {
        release();
        upsert.mockRestore();
        read.mockRestore();
        await workerPool.end();
      }
      expect((await bs.getBillingPayment(provider, "pay_concurrent_subscription"))?.status).toBe(
        "succeeded",
      );
      expect((await bs.getBillingSubscription(provider, "sub_concurrent_payment"))?.status).toBe(
        "active",
      );
      const watermark =
        olderSuccess && first === "success"
          ? "2026-08-20T10:01:59.000Z"
          : "2026-08-20T10:02:00.000Z";
      expect(
        new Date(
          (await bs.getBillingPayment(provider, "pay_concurrent_subscription"))!.providerUpdatedAt,
        ).toISOString(),
      ).toBe(watermark);
      expect(
        new Date(
          (await bs.getBillingSubscription(provider, "sub_concurrent_payment"))!.providerUpdatedAt,
        ).toISOString(),
      ).toBe(provider === "stripe" && olderSuccess ? "2026-08-20T10:01:59.000Z" : watermark);
      expect((await cm.getUserPlan(USER_ID)).planKey).toBe("pro");
      const checkout = await pool.query(
        "SELECT status FROM bursar.billing_checkout_intents WHERE id = $1",
        [intent.id],
      );
      expect(checkout.rows[0]?.status).toBe("completed");
    },
    30_000,
  );

  it.each([
    ["failure first", false, "pi_failed_attempt", false],
    ["paid first", true, "pi_failed_attempt", false],
    ["failure first without expanded payment", false, "in_ordered", false],
    ["paid first without expanded payment", true, "in_ordered", false],
    ["failure first, older payment", false, "pi_failed_attempt", true],
    ["paid first, older payment", true, "pi_failed_attempt", true],
    ["failure first, older payment, no expansion", false, "in_ordered", true],
    ["paid first, older payment, no expansion", true, "in_ordered", true],
  ] as const)(
    "keeps a Stripe invoice paid when %s",
    async (_case, paidFirst, paymentId, olderSuccess) => {
      const { bs, bm, cm } = await makePgComponents(pool);
      const subscription = {
        providerSubscriptionId: "sub_invoice_ordered",
        status: "active" as const,
        refs: { priceId: PRICE_ID },
      };
      const invoice = {
        providerInvoiceId: "in_ordered",
        amountPaidMinor: 1000,
        amountDueMinor: 1000,
        currency: "USD",
      };
      const paid: BillingEvent = {
        provider: PROVIDER,
        eventId: "evt_invoice_ordered_paid",
        eventType: "invoice.paid",
        occurredAt: olderSuccess ? "2026-08-20T10:01:59.000Z" : "2026-08-20T10:02:00.000Z",
        accountId: USER_ID,
        subscription,
        invoice: { ...invoice, status: "paid" },
      };
      const failed: BillingEvent = {
        provider: PROVIDER,
        eventId: "evt_invoice_ordered_failed",
        eventType: paymentId === "in_ordered" ? "invoice.payment_failed" : "payment.failed",
        occurredAt: "2026-08-20T10:02:00.000Z",
        accountId: USER_ID,
        subscription,
        invoice: { ...invoice, status: "open", amountPaidMinor: 0 },
      };
      if (paymentId !== "in_ordered") {
        failed.payment = {
          providerPaymentId: paymentId,
          amountMinor: 1000,
          taxMinor: 0,
          currency: "USD",
          purpose: "subscription",
          status: "failed",
        };
      }
      for (const event of paidFirst ? [paid, failed] : [failed, paid]) {
        expect((await bm.ingestBillingEvent(event)).handled).toBe(true);
      }
      expect((await bs.getBillingSubscription(PROVIDER, "sub_invoice_ordered"))?.status).toBe(
        "active",
      );
      expect((await cm.getUserPlan(USER_ID)).planKey).toBe("pro");
      const failedAttempt = await bs.getBillingPayment(PROVIDER, paymentId);
      if (paymentId === "in_ordered") {
        expect(failedAttempt).toBeNull();
      } else {
        expect(failedAttempt?.status).toBe("failed");
        const paymentRows = await pool.query(
          "SELECT provider_invoice_id FROM bursar.billing_payments WHERE provider = $1 AND provider_payment_id = $2",
          [PROVIDER, paymentId],
        );
        expect(paymentRows.rows).toEqual([{ provider_invoice_id: "in_ordered" }]);
      }
      const rows = await pool.query(
        "SELECT status FROM bursar.billing_invoices WHERE provider = $1 AND provider_invoice_id = $2",
        [PROVIDER, "in_ordered"],
      );
      expect(rows.rows).toEqual([{ status: "paid" }]);
    },
  );

  it("serializes a Stripe paid invoice against a failure from another payment attempt", async () => {
    const { bs, cm } = await makePgComponents(pool);
    const workers = new pg.Pool({
      connectionString: DATABASE_URL!,
      max: 4,
      application_name: "bursar_invoice_race",
      options:
        "-c statement_timeout=10000 -c lock_timeout=10000 -c idle_in_transaction_session_timeout=10000",
    });
    const store = new PostgresBillingStore({
      postgres: workers,
      tenantId: TEST_TENANT_ID,
      providerEnvironment: "test",
    });
    const service = new BillingService(store, { provisioning: cm });
    const intent = await bs.createOrGetCheckoutIntent({
      subjectId: USER_ID,
      provider: PROVIDER,
      operationKey: "invoice-race-checkout",
      checkoutKind: "subscription",
      productKey: "pro_monthly",
      requestDigest: "66".repeat(32),
      expiresAt: new Date(Date.now() + 86_400_000).toISOString(),
    });
    const common = {
      provider: PROVIDER,
      occurredAt: "2026-08-20T10:02:00.000Z",
      accountId: USER_ID,
      metadata: { checkout_intent_id: intent.id },
      subscription: {
        providerSubscriptionId: "sub_invoice_race",
        status: "active" as const,
        refs: { priceId: PRICE_ID },
      },
    };
    const invoice = {
      providerInvoiceId: "in_invoice_race",
      amountPaidMinor: 1000,
      amountDueMinor: 1000,
      currency: "USD",
    };
    let release!: () => void;
    let paidReady!: () => void;
    let failureStarted!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const ready = new Promise<void>((resolve) => {
      paidReady = resolve;
    });
    const started = new Promise<void>((resolve) => {
      failureStarted = resolve;
    });
    const observeOriginal = PostgresBillingStore.prototype.observeBillingInvoiceOutcome;
    const observe = vi
      .spyOn(PostgresBillingStore.prototype, "observeBillingInvoiceOutcome")
      .mockImplementation(async function (this: PostgresBillingStore, ...args) {
        if (args[2] === "failed") failureStarted();
        const result = await observeOriginal.apply(this, args);
        if (args[2] === "paid") {
          paidReady();
          await gate;
        }
        return result;
      });
    try {
      const paid = service.ingestBillingEvent({
        ...common,
        eventId: "evt_invoice_race_paid",
        eventType: "invoice.paid",
        invoice: { ...invoice, status: "paid" },
      });
      await waitForCheckpoint(ready, [paid], "the paid invoice checkpoint");
      const failed = service.ingestBillingEvent({
        ...common,
        eventId: "evt_invoice_race_failed",
        eventType: "payment.failed",
        invoice: { ...invoice, status: "open", amountPaidMinor: 0 },
        payment: {
          providerPaymentId: "pi_invoice_race_other_attempt",
          amountMinor: 1000,
          taxMinor: 0,
          currency: "USD",
          purpose: "subscription",
          status: "failed",
        },
      });
      await waitForCheckpoint(started, [paid, failed], "the failed invoice checkpoint");
      const deadline = performance.now() + 5_000;
      let blocked = false;
      while (!blocked && performance.now() < deadline) {
        const observation = await pool.query<{ blocked: boolean }>(
          `SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE application_name = 'bursar_invoice_race' AND wait_event = 'advisory' AND cardinality(pg_blocking_pids(pid)) > 0) AS blocked`,
        );
        blocked = observation.rows[0]!.blocked;
      }
      expect(blocked).toBe(true);
      release();
      expect((await paid).handled).toBe(true);
      expect(await failed).toMatchObject({ handled: true, action: "stale_payment_event" });
    } finally {
      release();
      observe.mockRestore();
      await workers.end();
    }
    expect((await bs.getBillingSubscription(PROVIDER, "sub_invoice_race"))?.status).toBe("active");
    expect((await cm.getUserPlan(USER_ID)).planKey).toBe("pro");
    expect((await bs.getBillingPayment(PROVIDER, "pi_invoice_race_other_attempt"))?.status).toBe(
      "failed",
    );
    const checkout = await pool.query(
      "SELECT status FROM bursar.billing_checkout_intents WHERE id = $1",
      [intent.id],
    );
    expect(checkout.rows[0]?.status).toBe("completed");
  }, 30_000);

  it("does not treat a different invoice failure as the paid receipt at the same instant", async () => {
    const { bs, bm } = await makePgComponents(pool);
    const subscription = {
      providerSubscriptionId: "sub_distinct_invoice",
      status: "active" as const,
      refs: { priceId: PRICE_ID },
    };
    const invoice = { amountPaidMinor: 1000, amountDueMinor: 1000, currency: "USD" };
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_distinct_invoice_paid",
      eventType: "invoice.paid",
      occurredAt: "2026-08-20T10:02:00.000Z",
      accountId: USER_ID,
      subscription,
      invoice: { ...invoice, providerInvoiceId: "in_paid_distinct", status: "paid" },
    });
    const failed = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_distinct_invoice_failed",
      eventType: "payment.failed",
      occurredAt: "2026-08-20T10:02:00.000Z",
      accountId: USER_ID,
      subscription,
      invoice: {
        ...invoice,
        providerInvoiceId: "in_failed_distinct",
        status: "open",
        amountPaidMinor: 0,
      },
      payment: {
        providerPaymentId: "pi_distinct_failed",
        amountMinor: 1000,
        taxMinor: 0,
        currency: "USD",
        purpose: "subscription",
        status: "failed",
      },
    });
    expect(failed).toMatchObject({ handled: true, action: "payment_failed_recorded" });
    expect((await bs.getBillingPayment(PROVIDER, "pi_distinct_failed"))?.status).toBe("failed");
    const saved = await bs.getBillingSubscription(PROVIDER, "sub_distinct_invoice");
    expect(saved?.status).toBe("past_due");
    expect(saved?.graceEndsAt).toBeTruthy();
  });

  it("rolls back a partially applied payment and permits the failed event to be retried", async () => {
    const { bs, cm } = await makePgComponents(pool);
    const callback = vi.fn();
    const bm = new BillingService(bs, {
      provisioning: cm,
      eventHandlers: { [BillingEventType.PAYMENT_FAILED]: callback },
    });
    const intent = await bs.createOrGetCheckoutIntent({
      subjectId: USER_ID,
      provider: PROVIDER,
      operationKey: "rollback-payment-checkout",
      checkoutKind: "subscription",
      productKey: "pro_monthly",
      requestDigest: "44".repeat(32),
      expiresAt: new Date(Date.now() + 86_400_000).toISOString(),
    });
    const paymentEvent: BillingEvent = {
      provider: PROVIDER,
      eventId: "evt_rollback_payment",
      eventType: "payment.failed",
      occurredAt: "2026-08-20T10:02:00.000Z",
      accountId: USER_ID,
      metadata: { checkout_intent_id: intent.id },
      payment: {
        providerPaymentId: "pay_rollback_payment",
        amountMinor: 1000,
        taxMinor: 0,
        currency: "USD",
        purpose: "subscription",
        status: "failed",
      },
    };
    const original = PostgresBillingStore.prototype.updateCheckoutIntent;
    const failure = vi
      .spyOn(PostgresBillingStore.prototype, "updateCheckoutIntent")
      .mockImplementation(async function (this: PostgresBillingStore, ...args) {
        await original.apply(this, args);
        throw new Error("injected failure after checkout update");
      });
    try {
      expect(await bm.ingestBillingEvent(paymentEvent)).toMatchObject({ handled: false });
    } finally {
      failure.mockRestore();
    }
    expect(callback).not.toHaveBeenCalled();
    expect(await bs.getBillingPayment(PROVIDER, "pay_rollback_payment")).toBeNull();
    const checkout = await pool.query(
      "SELECT status FROM bursar.billing_checkout_intents WHERE id = $1",
      [intent.id],
    );
    expect(checkout.rows[0]?.status).toBe("open");
    expect(await bm.ingestBillingEvent(paymentEvent)).toMatchObject({
      handled: true,
      action: "payment_failed_recorded",
    });
    expect(callback).toHaveBeenCalledOnce();
    expect((await bs.getBillingPayment(PROVIDER, "pay_rollback_payment"))?.status).toBe("failed");
    const retriedCheckout = await pool.query(
      "SELECT status FROM bursar.billing_checkout_intents WHERE id = $1",
      [intent.id],
    );
    expect(retriedCheckout.rows[0]?.status).toBe("failed");
  });

  it("rolls back payment effects and suppresses callbacks when event completion is fenced", async () => {
    const { bs, cm } = await makePgComponents(pool);
    const callback = vi.fn();
    const bm = new BillingService(bs, {
      provisioning: cm,
      eventHandlers: { [BillingEventType.PAYMENT_FAILED]: callback },
    });
    const intent = await bs.createOrGetCheckoutIntent({
      subjectId: USER_ID,
      provider: PROVIDER,
      operationKey: "fenced-payment-checkout",
      checkoutKind: "subscription",
      productKey: "pro_monthly",
      requestDigest: "55".repeat(32),
      expiresAt: new Date(Date.now() + 86_400_000).toISOString(),
    });
    const paymentEvent: BillingEvent = {
      provider: PROVIDER,
      eventId: "evt_fenced_payment",
      eventType: "payment.failed",
      occurredAt: "2026-08-20T10:02:00.000Z",
      accountId: USER_ID,
      metadata: { checkout_intent_id: intent.id },
      payment: {
        providerPaymentId: "pay_fenced_payment",
        amountMinor: 1000,
        taxMinor: 0,
        currency: "USD",
        purpose: "subscription",
        status: "failed",
      },
    };
    const completion = vi
      .spyOn(PostgresBillingStore.prototype, "completeBillingEvent")
      .mockResolvedValue(false);
    try {
      expect(await bm.ingestBillingEvent(paymentEvent)).toMatchObject({
        handled: false,
        error: "billing_event_completion_rejected",
      });
    } finally {
      completion.mockRestore();
    }
    expect(callback).not.toHaveBeenCalled();
    expect(await bs.getBillingPayment(PROVIDER, "pay_fenced_payment")).toBeNull();
    const checkout = await pool.query(
      "SELECT status FROM bursar.billing_checkout_intents WHERE id = $1",
      [intent.id],
    );
    expect(checkout.rows[0]?.status).toBe("open");
    expect(await bm.ingestBillingEvent(paymentEvent)).toMatchObject({ handled: true });
    expect(callback).toHaveBeenCalledOnce();
  });

  it("does not revoke a newer active subscription when an older one is cancelled", async () => {
    const { cm, bm, bs } = await makePgComponents(pool);

    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_sub_stale_old_create",
      eventType: "subscription.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID3,
      subscription: {
        providerSubscriptionId: "sub_stale_old",
        status: "active",
        periodStart: "2025-06-01T00:00:00Z",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    await bs.upsertBillingSubscription({
      provider: "dodo",
      providerSubscriptionId: "sub_stale_new",
      userId: USER_ID3,
      offerKey: "pro_monthly",
      status: "active",
      providerUpdatedAt: "2025-01-01T00:00:00Z",
      cancelAtPeriodEnd: false,
    });
    await cm.setUserPlan(USER_ID3, "pro");

    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_sub_stale_old_cancel",
      eventType: "subscription.canceled",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID3,
      subscription: {
        providerSubscriptionId: "sub_stale_old",
        status: "canceled",
      },
    });

    const plan = await cm.getUserPlan(USER_ID3);
    expect(plan.planId).not.toBeNull();
    expect((await bs.getBillingSubscription("dodo", "sub_stale_new"))?.status).toBe("active");
  });

  it("switches cross-provider entitlement without falsifying provider status", async () => {
    const { bm, bs, cm } = await makePgComponents(pool);
    const config = structuredClone(PRICING_DICT);
    Object.assign(config.plans.pro, {
      allowed_operations: ["inference"],
      credit_allowance: {
        amount: "100000",
        priority: 5,
        window: { type: "plan_assignment", interval: { unit: "month", count: 1 }, timezone: "UTC" },
      },
      quotas: {
        tokens: {
          operation: "inference",
          measure: "tokens",
          limit: "5",
          window: {
            type: "plan_assignment",
            interval: { unit: "month", count: 1 },
            timezone: "UTC",
          },
          enforcement: "block",
        },
      },
    });
    await cm.catalog.publishAndActivate(config);
    const oldStart = new Date(Date.now() - 5 * 86400000).toISOString();
    const newStart = new Date(Date.now() - 2 * 86400000).toISOString();
    await bm.ingestBillingEvent({
      provider: "stripe",
      eventId: "evt_provider_migration_stripe",
      eventType: "subscription.created",
      occurredAt: "2025-06-01T00:00:00Z",
      accountId: USER_ID2,
      subscription: {
        providerSubscriptionId: "sub_provider_migration_stripe",
        status: "active",
        periodStart: oldStart,
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    await cm.deduct(
      USER_ID2,
      { operation: "inference", measures: { tokens: 3 } },
      { idempotencyKey: "migration-before" },
    );
    const before = await pool.query(
      `SELECT starts_at FROM bursar.account_plan_assignments WHERE account_id = (SELECT id FROM bursar.credit_accounts WHERE subject_id = $1)`,
      [USER_ID2],
    );
    await bm.ingestBillingEvent({
      provider: "dodo",
      eventId: "evt_provider_migration_dodo",
      eventType: "subscription.created",
      occurredAt: "2025-06-02T00:00:00Z",
      accountId: USER_ID2,
      subscription: {
        providerSubscriptionId: "sub_provider_migration_dodo",
        status: "active",
        periodStart: newStart,
        refs: { productId: "prod_dodo_monthly" },
      },
    });

    await bm.ingestBillingEvent({
      provider: "dodo",
      eventId: "evt_provider_migration_new_update",
      eventType: "subscription.updated",
      occurredAt: "2025-06-03T00:00:00Z",
      accountId: USER_ID2,
      subscription: {
        providerSubscriptionId: "sub_provider_migration_dodo",
        status: "active",
        periodStart: newStart,
        refs: { productId: "prod_dodo_monthly" },
      },
    });
    const after = await pool.query(
      `SELECT starts_at FROM bursar.account_plan_assignments WHERE account_id = (SELECT id FROM bursar.credit_accounts WHERE subject_id = $1)`,
      [USER_ID2],
    );
    expect(before.rows[0].starts_at).toEqual(new Date(oldStart));
    expect(after.rows[0].starts_at).toEqual(new Date(newStart));
    const newWindowDeduction = await cm.deduct(
      USER_ID2,
      { operation: "inference", measures: { tokens: 3 } },
      { idempotencyKey: "migration-after" },
    );
    expect(newWindowDeduction.allowanceConsumed.toString()).toBe("3");
    const windows = await pool.query(
      `SELECT consumed FROM bursar.allowance_windows WHERE account_id = (SELECT id FROM bursar.credit_accounts WHERE subject_id = $1)`,
      [USER_ID2],
    );
    expect(windows.rows).toHaveLength(2);
    expect(windows.rows.map((row) => Number(row.consumed))).toEqual([3, 3]);
    await bm.ingestBillingEvent({
      provider: "stripe",
      eventId: "evt_provider_migration_late",
      eventType: "subscription.updated",
      occurredAt: "2025-06-03T00:00:00Z",
      accountId: USER_ID2,
      subscription: {
        providerSubscriptionId: "sub_provider_migration_stripe",
        status: "active",
        periodStart: oldStart,
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    const superseded = await pool.query(
      `SELECT provider, status, entitlement_deselected_at IS NOT NULL AS superseded FROM bursar.billing_subscriptions WHERE subject_id = $1 ORDER BY provider`,
      [USER_ID2],
    );
    expect(superseded.rows).toEqual([
      { provider: "dodo", status: "active", superseded: false },
      { provider: "stripe", status: "active", superseded: true },
    ]);
    await bm.ingestBillingEvent({
      provider: "stripe",
      eventId: "evt_provider_migration_cancel",
      eventType: "subscription.canceled",
      occurredAt: "2025-06-04T00:00:00Z",
      accountId: USER_ID2,
      subscription: { providerSubscriptionId: "sub_provider_migration_stripe", status: "canceled" },
    });
    expect(
      (await bs.getBillingSubscription("stripe", "sub_provider_migration_stripe"))?.status,
    ).toBe("canceled");
    const selected = await pool.query(
      `SELECT provider, entitlement_selected_at IS NOT NULL AS selected,
              entitlement_deselected_at IS NOT NULL AS superseded
       FROM bursar.billing_subscriptions
       WHERE subject_id = $1
       ORDER BY provider`,
      [USER_ID2],
    );
    expect(selected.rows).toEqual([
      { provider: "dodo", selected: true, superseded: false },
      { provider: "stripe", selected: true, superseded: true },
    ]);
  });

  it("quarantines a second current subscription for the same provider", async () => {
    const { bm, bs } = await makePgComponents(pool);
    const first = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_sub_conflict_first",
      eventType: "subscription.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID3,
      subscription: {
        providerSubscriptionId: "sub_conflict_first",
        status: "active",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    const second = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_sub_conflict_second",
      eventType: "subscription.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID3,
      subscription: {
        providerSubscriptionId: "sub_conflict_second",
        status: "active",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    expect(first).toMatchObject({
      handled: true,
      action: "subscription_created",
    });
    expect(second).toEqual({ handled: false, error: "subscription_conflict" });
    expect(await bs.getBillingSubscription(PROVIDER, "sub_conflict_second")).toBeNull();
    const conflicts = await pool.query(
      `SELECT duplicate_provider_subscription_id, existing_subscription_id IS NOT NULL AS linked
       FROM bursar.billing_subscription_conflicts`,
    );
    expect(conflicts.rows).toEqual([
      {
        duplicate_provider_subscription_id: "sub_conflict_second",
        linked: true,
      },
    ]);
  });

  it("quarantines one of two concurrently created same-provider subscriptions", async () => {
    const { bm, bs } = await makePgComponents(pool);
    const results = await Promise.all(
      ["a", "b"].map((suffix) =>
        bm.ingestBillingEvent({
          provider: PROVIDER,
          eventId: `evt_concurrent_subscription_${suffix}`,
          eventType: "subscription.created",
          occurredAt: new Date().toISOString(),
          accountId: USER_ID3,
          subscription: {
            providerSubscriptionId: `sub_concurrent_${suffix}`,
            status: "active",
            refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
          },
        }),
      ),
    );
    expect(results.filter((result) => result.handled)).toHaveLength(1);
    expect(results.filter((result) => result.error === "subscription_conflict")).toHaveLength(1);
    expect(
      (await bs.getUserSubscriptions(USER_ID3)).filter((subscription) =>
        subscription.providerSubscriptionId.startsWith("sub_concurrent_"),
      ),
    ).toHaveLength(1);
    const conflicts = await pool.query(
      "SELECT count(*)::int AS count FROM bursar.billing_subscription_conflicts WHERE subject_id = $1",
      [USER_ID3],
    );
    expect(conflicts.rows[0]?.count).toBe(1);
  });

  it("closes checkout intents when payment failure or expiry is received", async () => {
    const { bm, bs } = await makePgComponents(pool);
    const failedIntent = await bs.createOrGetCheckoutIntent({
      subjectId: USER_ID,
      provider: PROVIDER,
      operationKey: "checkout-payment-failed",
      checkoutKind: "subscription",
      productKey: "pro_monthly",
      requestDigest: "11".repeat(32),
      expiresAt: new Date(Date.now() + 86_400_000).toISOString(),
    });
    const replayedIntent = await bs.createOrGetCheckoutIntent({
      subjectId: USER_ID,
      provider: PROVIDER,
      operationKey: "checkout-payment-failed",
      checkoutKind: "subscription",
      productKey: "pro_monthly",
      requestDigest: "11".repeat(32),
      expiresAt: new Date(Date.now() + 86_400_000).toISOString(),
    });
    expect(replayedIntent.id).toBe(failedIntent.id);

    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_checkout_payment_failed",
      eventType: "payment.failed",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      metadata: { checkout_intent_id: failedIntent.id },
      payment: {
        providerPaymentId: "pay_checkout_failed",
        amountMinor: 1900,
        taxMinor: 0,
        currency: "USD",
        purpose: "subscription",
        status: "failed",
      },
    });

    const failedRow = await pool.query(
      "SELECT status FROM bursar.billing_checkout_intents WHERE id = $1",
      [failedIntent.id],
    );
    expect(failedRow.rows[0]?.status).toBe("failed");

    const expiredIntent = await bs.createOrGetCheckoutIntent({
      subjectId: USER_ID2,
      provider: PROVIDER,
      operationKey: "checkout-expired",
      checkoutKind: "subscription",
      productKey: "pro_monthly",
      requestDigest: "22".repeat(32),
      expiresAt: new Date(Date.now() + 86_400_000).toISOString(),
    });
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_checkout_expired",
      eventType: "checkout.expired",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID2,
      metadata: { checkout_intent_id: expiredIntent.id },
    });
    const expiredRow = await pool.query(
      "SELECT status FROM bursar.billing_checkout_intents WHERE id = $1",
      [expiredIntent.id],
    );
    expect(expiredRow.rows[0]?.status).toBe("expired");
    const lateCompletion = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_checkout_late_completed",
      eventType: "checkout.completed",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID2,
      metadata: { checkout_intent_id: expiredIntent.id },
    });
    expect(lateCompletion.handled).toBe(true);
    expect((await bs.getCheckoutIntent(expiredIntent.id, USER_ID2))?.status).toBe("completed");
  });

  it("does not let a checkout webhook advance a different account's intent", async () => {
    const { bm, bs } = await makePgComponents(pool);
    const checkout = await bs.createOrGetCheckoutIntent({
      subjectId: USER_ID,
      provider: PROVIDER,
      operationKey: "checkout-owner",
      checkoutKind: "subscription",
      productKey: "pro_monthly",
      requestDigest: "12".repeat(32),
      expiresAt: new Date(Date.now() + 86_400_000).toISOString(),
      providerCustomerId: "customer-original",
    });
    expect(checkout.providerCustomerId).toBe("customer-original");
    const wrong = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_checkout_wrong_owner",
      eventType: "checkout.completed",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID2,
      metadata: { checkout_intent_id: checkout.id },
    });
    expect(wrong.handled).toBe(false);
    expect((await bs.getCheckoutIntent(checkout.id, USER_ID))?.status).toBe("open");
    const wrongProvider = await bm.ingestBillingEvent({
      provider: "another-provider",
      eventId: "evt_checkout_wrong_provider",
      eventType: "checkout.completed",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      metadata: { checkout_intent_id: checkout.id },
    });
    expect(wrongProvider.handled).toBe(false);
    expect((await bs.getCheckoutIntent(checkout.id, USER_ID))?.status).toBe("open");
    const correct = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_checkout_right_owner",
      eventType: "checkout.completed",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      metadata: { checkout_intent_id: checkout.id },
    });
    expect(correct.handled).toBe(true);
    expect((await bs.getCheckoutIntent(checkout.id, USER_ID))?.status).toBe("completed");
  });

  it("topup credit grant", async () => {
    const { cm, bm } = await makePgComponents(pool);
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_customer_2",
      eventType: "customer.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID2,
      customer: { providerCustomerId: CUSTOMER_ID2 },
    });
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_payment_2",
      eventType: "payment.succeeded",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID2,
      customer: { providerCustomerId: CUSTOMER_ID2 },
      payment: {
        providerPaymentId: "py_test456",
        amountMinor: 2000,
        taxMinor: 0,
        currency: "USD",
        refs: { productId: "prod_topup", priceId: PRICE_ID_TOPUP },
        purpose: "credit_topup",
        status: "succeeded",
      },
    });
    const balance = await cm.getBalance(USER_ID2);
    expect(balance.balance.toString()).toBe("2000");
  });

  it("derives topup credits from the settled amount and ignores metadata credit claims", async () => {
    const { cm, bm } = await makePgComponents(pool);
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_payment_metadata_credits",
      eventType: "payment.succeeded",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID2,
      metadata: { credits: "999999" },
      payment: {
        providerPaymentId: "py_metadata_credits",
        amountMinor: 2000,
        taxMinor: 0,
        currency: "USD",
        refs: { productId: "prod_topup", priceId: PRICE_ID_TOPUP },
        purpose: "credit_topup",
        status: "succeeded",
      },
    });

    const balance = await cm.getBalance(USER_ID2);
    expect(balance.balance.toString()).toBe("2000");
  });

  it("subscription pause resume", async () => {
    const { cm, bm } = await makePgComponents(pool);
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_cus_pause",
      eventType: "customer.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID2,
      customer: { providerCustomerId: CUSTOMER_ID2 },
    });
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_sub_pause_1",
      eventType: "subscription.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID2,
      customer: { providerCustomerId: CUSTOMER_ID2 },
      subscription: {
        providerSubscriptionId: SUB_ID2,
        status: "active",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    expect((await cm.getUserPlan(USER_ID2)).planId).not.toBeNull();

    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_sub_pause_2",
      eventType: "subscription.paused",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID2,
      customer: { providerCustomerId: CUSTOMER_ID2 },
      subscription: { providerSubscriptionId: SUB_ID2 },
    });
    expect((await cm.getUserPlan(USER_ID2)).planKey).toBe("free");

    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_sub_pause_3",
      eventType: "subscription.resumed",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID2,
      customer: { providerCustomerId: CUSTOMER_ID2 },
      subscription: {
        providerSubscriptionId: SUB_ID2,
        status: "active",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    expect((await cm.getUserPlan(USER_ID2)).planId).not.toBeNull();
  });

  it("fails a valid event type without a registered handler", async () => {
    const { bm } = await makePgComponents(pool);
    const result = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_unhandled",
      eventType: "payment_method.attached",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      invoice: {
        providerInvoiceId: "in_unhandled",
        status: "draft",
        amountPaidMinor: 0,
        amountDueMinor: 0,
        currency: "USD",
      },
    });
    expect(result.handled).toBe(false);
    expect(result.error).toBe("unhandled_event_type");
  });

  it("duplicate event skips side effects", async () => {
    const { bs, bm } = await makePgComponents(pool);
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_cus_dup",
      eventType: "customer.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      customer: { providerCustomerId: "cus_dup_test" },
    });
    expect(await bs.getBillingCustomer(PROVIDER, "cus_dup_test")).toBe(USER_ID);
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_cus_dup",
      eventType: "customer.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID2,
      customer: { providerCustomerId: "cus_dup_test" },
    });
    expect(await bs.getBillingCustomer(PROVIDER, "cus_dup_test")).toBe(USER_ID);
  });

  it("provider scoped event id", async () => {
    const { bs } = await makePgComponents(pool);
    expect((await bs.claimBillingEvent("stripe", "evt_prov_scope", "test.event")).status).toBe(
      "claimed",
    );
    expect((await bs.claimBillingEvent("dodo", "evt_prov_scope", "test.event")).status).toBe(
      "claimed",
    );
  });

  // ── Dodo-shaped integration tests (regression: realistic payloads) ────

  const dodoProductId = "prod_dodo_monthly";

  it("dodo: full subscription lifecycle through ingest (regression: no data.id, JS dates)", async () => {
    const { cm, bm, bs } = await makePgComponents(pool);

    // Step 1: customer created — ingested directly like Dodo mapper would
    await bm.ingestBillingEvent({
      provider: "dodo",
      eventId: "dodo:customer.created:cus_dodo_lifecycle",
      eventType: "customer.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID5,
      customer: { providerCustomerId: "cus_dodo_lifecycle" },
    });

    // Exercise the official local signature verifier and the real event mapper.
    // The subscription payload intentionally has no data.id and uses JS dates.
    const secret = Buffer.from("bursar-test-webhook-secret");
    const webhookKey = `whsec_${secret.toString("base64")}`;
    const rawBody = JSON.stringify({
      type: "subscription.active",
      timestamp: "2026-07-18T05:15:24.000Z",
      data: {
        subscription_id: "sub_dodo_lifecycle",
        status: "active",
        product_id: dodoProductId,
        payment_frequency_interval: "Month",
        payment_frequency_count: 1,
        previous_billing_date: new Date("2026-07-18T05:15:24.000Z").toString(),
        next_billing_date: new Date("2026-08-18T05:15:24.000Z").toString(),
        metadata: { bursar_account_id: USER_ID5 },
      },
    });
    const webhookId = "msg_dodo_lifecycle";
    const timestamp = String(Math.floor(Date.now() / 1000));
    const signature = createHmac("sha256", secret)
      .update(`${webhookId}.${timestamp}.${rawBody}`)
      .digest("base64");
    const request = {
      rawBody,
      headers: {
        "webhook-id": webhookId,
        "webhook-timestamp": timestamp,
        "webhook-signature": `v1,${signature}`,
      },
    };
    const client = new DodoPayments({ bearerToken: "test-token" });
    const provider = new DodoProvider({
      getClient: () => client,
      webhookKey,
      eventSink: bm,
    });
    const ingest = vi.spyOn(bm, "ingestBillingEvent");
    const invalidRequest = {
      ...request,
      headers: { ...request.headers, "webhook-signature": "v1,invalid" },
    };
    expect((await provider.handleWebhook(invalidRequest)).received).toBe(false);
    expect(ingest).not.toHaveBeenCalled();
    expect((await provider.handleWebhook(request)).received).toBe(true);
    expect((await provider.handleWebhook(request)).received).toBe(true);
    expect(ingest).toHaveBeenCalledTimes(2);
    await expect(ingest.mock.results[1]!.value).resolves.toMatchObject({
      handled: true,
      action: "duplicate",
    });

    // Verify subscription was created
    const stored = await bs.getBillingSubscription("dodo", "sub_dodo_lifecycle");
    expect(stored).not.toBeNull();
    expect(stored!.status).toBe("active");
    expect(stored!.interval).toBe("month");
    expect(stored!.intervalCount).toBe(1);
    expect(stored!.currentPeriodStart).toBe("2026-07-18T05:15:24.000Z");
    expect(stored!.currentPeriodEnd).toBe("2026-08-18T05:15:24.000Z");

    // Verify plan was provisioned
    const plan = await cm.getUserPlan(USER_ID5);
    expect(plan.planId).not.toBeNull();
    expect(plan.planAssignedAt).not.toBeNull();
  });

  it("dodo: distinct microsecond webhooks advance the subscription", async () => {
    const { bm, bs } = await makePgComponents(pool);
    const secret = Buffer.from("microsecond-webhook-secret");
    const provider = new DodoProvider({
      getClient: () => new DodoPayments({ bearerToken: "test-token" }),
      webhookKey: `whsec_${secret.toString("base64")}`,
      eventSink: bm,
    });
    const send = async (instant: string, status: string, webhookId: string, payment = false) => {
      const rawBody = JSON.stringify({
        type: payment ? "payment.failed" : "subscription.updated",
        timestamp: instant,
        data: {
          subscription_id: "sub_dodo_microseconds",
          product_id: dodoProductId,
          status,
          ...(payment && {
            payment_id: "pay_dodo_microseconds",
            total_amount: 1000,
            tax: 0,
            currency: "USD",
            charge_type: "renewal",
          }),
          metadata: { bursar_account_id: USER_ID5 },
        },
      });
      const timestamp = String(Math.floor(Date.now() / 1000));
      const signature = createHmac("sha256", secret)
        .update(`${webhookId}.${timestamp}.${rawBody}`)
        .digest("base64");
      return provider.handleWebhook({
        rawBody,
        headers: {
          "webhook-id": webhookId,
          "webhook-timestamp": timestamp,
          "webhook-signature": `v1,${signature}`,
        },
      });
    };
    expect((await send("2026-07-18T05:15:24.000100Z", "active", "msg_micro_1")).received).toBe(
      true,
    );
    expect(
      (await send("2026-07-18T05:15:24.000500Z", "failed", "msg_micro_payment", true)).received,
    ).toBe(true);
    expect((await bs.getBillingSubscription("dodo", "sub_dodo_microseconds"))?.status).toBe(
      "past_due",
    );
    expect((await send("2026-07-18T05:15:24.000900Z", "on_hold", "msg_micro_2")).received).toBe(
      true,
    );
    const stored = await bs.getBillingSubscription("dodo", "sub_dodo_microseconds");
    expect(stored?.status).toBe("past_due");
    expect(stored?.providerUpdatedAt).toBe("2026-07-18T05:15:24.000900Z");
    const events = await pool.query(
      "SELECT count(*)::int AS count FROM bursar.billing_events WHERE provider = 'dodo' AND event_type = 'subscription.updated' AND status = 'completed'",
    );
    expect(events.rows[0]?.count).toBe(2);
  });

  it("dodo: signed submicrosecond deliveries retain distinct durable identities", async () => {
    const { bm } = await makePgComponents(pool);
    const secret = Buffer.from("signed-submicrosecond-test");
    const provider = new DodoProvider({
      getClient: () => new DodoPayments({ bearerToken: "test" }),
      webhookKey: `whsec_${secret.toString("base64")}`,
      eventSink: bm,
    });
    const requests = ["123400111", "123400122", "123400123456"].map((fraction, index) => {
      const rawBody = JSON.stringify({
        type: "subscription.updated",
        timestamp: `2026-07-18T05:15:24.${fraction}Z`,
        data: {
          subscription_id: "sub_signed_submicro",
          product_id: dodoProductId,
          status: "active",
          metadata: { bursar_account_id: USER_ID5 },
        },
      });
      const id = `msg_signed_submicro_${index}`;
      const timestamp = String(Math.floor(Date.now() / 1000));
      const signature = createHmac("sha256", secret)
        .update(`${id}.${timestamp}.${rawBody}`)
        .digest("base64");
      return {
        rawBody,
        headers: {
          "webhook-id": id,
          "webhook-timestamp": timestamp,
          "webhook-signature": `v1,${signature}`,
        },
      };
    });
    for (const request of requests)
      expect((await provider.handleWebhook(request)).received).toBe(true);
    for (const request of requests)
      expect((await provider.handleWebhook(request)).received).toBe(true);
    const events = await pool.query(
      "SELECT provider_event_id, status FROM bursar.billing_events WHERE provider = 'dodo' AND provider_event_id LIKE 'msg_signed_submicro_%' ORDER BY provider_event_id",
    );
    expect(events.rows).toEqual([
      {
        provider_event_id: "msg_signed_submicro_0",
        status: "completed",
      },
      {
        provider_event_id: "msg_signed_submicro_1",
        status: "completed",
      },
      {
        provider_event_id: "msg_signed_submicro_2",
        status: "completed",
      },
    ]);
  });

  it("dodo: subscription.active provisions a plan while the provider is trialing", async () => {
    const { cm, bm, bs } = await makePgComponents(pool);

    await mapDodoEvent(
      "subscription.active",
      {
        subscription_id: "sub_dodo_trialing",
        customer_id: "cus_dodo_trialing",
        status: "trialing",
        product_id: dodoProductId,
        payment_frequency_interval: "Month",
        payment_frequency_count: 1,
        next_billing_date: new Date(Date.now() + 86400000 * 30).toString(),
      },
      USER_ID5,
      {},
      bm,
    );

    const subscription = await bs.getBillingSubscription("dodo", "sub_dodo_trialing");
    expect(subscription?.status).toBe("trialing");
    expect((await cm.getUserPlan(USER_ID5)).planId).not.toBeNull();
  });

  it("dodo: preserves extended and shortened trials using stored trial state", async () => {
    const { bm, bs } = await makePgComponents(pool);
    const send = async (
      type: string,
      timestamp: string,
      next: string,
      id: string,
      accountId = USER_ID5,
      trialDays = 14,
    ) => {
      const group =
        id === "late"
          ? "late"
          : id.startsWith("paid")
            ? "paid"
            : id.startsWith("end")
              ? "end"
              : id.startsWith("paused-first")
                ? "paused"
                : "moving";
      await handleDodoBillingEvent(
        {
          type,
          timestamp,
          data: {
            subscription_id: `sub_dodo_${group}_trial`,
            customer_id: `cus_${group}`,
            product_id: dodoProductId,
            status: "active",
            created_at: "2026-01-01T00:00:00Z",
            trial_period_days: trialDays,
            next_billing_date: next,
          },
        },
        accountId,
        {},
        bm,
        `trial-${id}`,
      );
    };
    const get = () => bs.getBillingSubscription("dodo", "sub_dodo_moving_trial");
    await send("subscription.active", "2026-01-01T00:00:00Z", "2026-01-15T00:00:00Z", "start");
    expect(await get()).toMatchObject({ status: "trialing", trialEnd: "2026-01-15T00:00:00.000Z" });
    await send("subscription.updated", "2026-01-10T00:00:00Z", "2026-01-31T00:00:00Z", "extend");
    await send("subscription.paused", "2026-01-11T00:00:00Z", "2026-01-31T00:00:00Z", "pause");
    expect(await get()).toMatchObject({ status: "paused", trialEnd: "2026-01-31T00:00:00.000Z" });
    await send("subscription.unpaused", "2026-01-12T00:00:00Z", "2026-01-31T00:00:00Z", "resume");
    expect(await get()).toMatchObject({ status: "trialing", trialEnd: "2026-01-31T00:00:00.000Z" });
    await send(
      "subscription.renewed",
      "2026-01-13T00:00:00Z",
      "2026-01-31T00:00:00Z",
      "trial-renewal",
    );
    expect(await get()).toMatchObject({ status: "trialing", trialEnd: "2026-01-31T00:00:00.000Z" });
    await send(
      "subscription.updated",
      "2026-01-20T00:00:00Z",
      "2026-02-10T00:00:00Z",
      "extend-again",
    );
    expect(await get()).toMatchObject({ status: "trialing", trialEnd: "2026-02-10T00:00:00.000Z" });
    await send("subscription.updated", "2026-01-21T00:00:00Z", "2026-01-22T00:00:00Z", "shorten");
    await send("subscription.renewed", "2026-01-23T00:00:00Z", "2026-02-23T00:00:00Z", "renew");
    expect(await get()).toMatchObject({ status: "active", trialEnd: "2026-01-22T00:00:00.000Z" });
    await send("subscription.updated", "2026-01-24T00:00:00Z", "2026-02-23T00:00:00Z", "after");
    expect(await get()).toMatchObject({ status: "active", trialEnd: "2026-01-22T00:00:00.000Z" });
    await send(
      "subscription.renewed",
      "2026-06-01T00:00:00Z",
      "2026-07-01T00:00:00Z",
      "late",
      USER_ID4,
    );
    expect(await bs.getBillingSubscription("dodo", "sub_dodo_late_trial")).toMatchObject({
      status: "active",
      trialEnd: null,
    });
    await send(
      "subscription.active",
      "2026-01-01T00:00:00Z",
      "2026-02-01T00:00:00Z",
      "paid-start",
      USER_ID,
      0,
    );
    await send(
      "subscription.updated",
      "2026-01-04T00:00:00Z",
      "2026-02-01T00:00:00Z",
      "paid-change",
      USER_ID,
    );
    expect(await bs.getBillingSubscription("dodo", "sub_dodo_paid_trial")).toMatchObject({
      status: "active",
      trialEnd: null,
    });
    await send(
      "subscription.active",
      "2026-01-01T00:00:00Z",
      "2026-01-15T00:00:00Z",
      "end-start",
      USER_ID2,
    );
    await send(
      "subscription.updated",
      "2026-01-02T00:00:00Z",
      "2026-02-02T00:00:00Z",
      "end-change",
      USER_ID2,
      0,
    );
    expect(await bs.getBillingSubscription("dodo", "sub_dodo_end_trial")).toMatchObject({
      status: "active",
      trialEnd: "2026-01-02T00:00:00.000Z",
    });
    await send(
      "subscription.paused",
      "2026-01-02T00:00:00Z",
      "2026-01-15T00:00:00Z",
      "paused-first",
      USER_ID3,
    );
    expect(await bs.getBillingSubscription("dodo", "sub_dodo_paused_trial")).toMatchObject({
      status: "paused",
      offerId: expect.any(String),
      trialEnd: "2026-01-15T00:00:00.000Z",
    });
  });

  it("dodo: multiple subscription events with distinct IDs all succeed (regression: original Bug 1)", async () => {
    const { bs, bm } = await makePgComponents(pool);

    // Pre-create customer + user
    await bm.ingestBillingEvent({
      provider: "dodo",
      eventId: "evt_dodo_multi_cus",
      eventType: "customer.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID5,
      customer: { providerCustomerId: "cus_dodo_multi" },
    });

    const events = [
      ["subscription.active", "subscription.created"],
      ["subscription.renewed", "subscription.renewed"],
      ["subscription.updated", "subscription.updated"],
    ] as const;
    for (const [providerType] of events) {
      await mapDodoEvent(
        providerType,
        {
          subscription_id: "sub_dodo_multi_1",
          status: "active",
          product_id: dodoProductId,
        },
        USER_ID5,
        {},
        bm,
      );
    }

    const eventIds = events.map(([providerType]) => dodoEventId(providerType, "sub_dodo_multi_1"));
    const persisted = await pool.query<{
      provider_event_id: string;
      event_type: string;
      status: string;
    }>(
      `SELECT provider_event_id, event_type, status FROM bursar.billing_events
       WHERE tenant_id = $1::uuid AND provider = 'dodo' AND provider_environment = 'test'
         AND provider_event_id = ANY($2::text[])`,
      [TEST_TENANT_ID, eventIds],
    );
    expect(persisted.rows).toHaveLength(3);
    expect(persisted.rows).toEqual(
      expect.arrayContaining(
        events.map(([providerType, eventType]) => ({
          provider_event_id: dodoEventId(providerType, "sub_dodo_multi_1"),
          event_type: eventType,
          status: "completed",
        })),
      ),
    );
    expect(await bs.getBillingSubscription("dodo", "sub_dodo_multi_1")).not.toBeNull();
  });

  it("sync offers adds new", async () => {
    const { bs, cm } = await makePgComponents(pool);
    await cm.catalog.publishAndActivate({
      ...PRICING_DICT,
      commerce: {
        ...PRICING_DICT.commerce,
        offers: {
          ...PRICING_DICT.commerce.offers,
          new_offer: {
            type: "subscription",
            display_name: "New Offer",
            price: { amount_minor: 1000, currency: "USD" },
            plan: "free",
            billing_interval: { unit: "month", count: 1 },
            providers: {
              stripe: {
                type: "stripe_price",
                price_id: "price_new_offer",
              },
            },
          },
        },
      },
    });
    const newOffer = await bs.resolveBillingOffer("stripe", null, "price_new_offer");
    expect(newOffer).not.toBeNull();
    expect(newOffer!.offerKey).toBe("new_offer");
  });

  it("cycle grant credits granted", async () => {
    const { cm, bm } = await makePgComponents(pool);
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_cus_cg1",
      eventType: "customer.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID3,
      customer: { providerCustomerId: CUSTOMER_ID2 },
    });
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_sub_cg1",
      eventType: "invoice.paid",
      invoice: {
        providerInvoiceId: "invoice_cycle_first",
        status: "paid",
        amountPaidMinor: 5000,
        amountDueMinor: 5000,
        currency: "USD",
      },
      occurredAt: new Date().toISOString(),
      accountId: USER_ID3,
      customer: { providerCustomerId: CUSTOMER_ID2 },
      subscription: {
        providerSubscriptionId: "sub_cg_test",
        status: "active",
        periodStart: "2025-06-01T00:00:00Z",
        periodEnd: "2025-07-01T00:00:00Z",
        refs: {
          productId: "prod_cycle_grant",
          priceId: "price_cycle_grant_5000",
        },
        interval: "month",
        intervalCount: 1,
      },
    });
    const balance = await cm.getBalance(USER_ID3);
    expect(balance.balance.toString()).toBe("5000");
    const duplicateInvoice = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_same_invoice_different_event",
      eventType: "invoice.paid",
      occurredAt: new Date(Date.now() + 1000).toISOString(),
      accountId: USER_ID3,
      invoice: {
        providerInvoiceId: "invoice_cycle_first",
        status: "paid",
        amountPaidMinor: 5000,
        amountDueMinor: 5000,
        currency: "USD",
      },
      subscription: {
        providerSubscriptionId: "sub_cg_test",
        status: "active",
        periodEnd: "2025-07-01T00:00:00Z",
        refs: { priceId: "price_cycle_grant_5000" },
      },
    });
    expect(duplicateInvoice.handled).toBe(true);
    const second = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_sub_cg_payment",
      eventType: "payment.succeeded",
      occurredAt: new Date(Date.now() - 60_000).toISOString(),
      accountId: USER_ID3,
      payment: {
        providerPaymentId: "pay_sub_cg",
        amountMinor: 1000,
        taxMinor: 0,
        currency: "USD",
        purpose: "subscription",
        status: "succeeded",
      },
      subscription: {
        providerSubscriptionId: "sub_cg_test",
        status: "active",
        periodStart: "2025-06-01T00:00:00Z",
        periodEnd: "2025-07-01T00:00:00Z",
        refs: {
          productId: "prod_cycle_grant",
          priceId: "price_cycle_grant_5000",
        },
      },
    });
    expect(second.handled).toBe(true);
    expect((await cm.getBalance(USER_ID3)).balance.toString()).toBe("5000");
    const grants = await pool.query(
      "SELECT count(*)::int AS count, count(payment_id)::int AS linked FROM bursar.billing_credit_grants WHERE subject_id = $1 AND subscription_id IS NOT NULL",
      [USER_ID3],
    );
    expect(grants.rows[0].count).toBe(1);
    expect(grants.rows[0].linked).toBe(0);
    expect((await bm.listBillingInvoices(USER_ID3)).items).toEqual(
      expect.arrayContaining([expect.objectContaining({ providerInvoiceId: "pay_sub_cg" })]),
    );
  });

  it("refund clawback deducts credits", async () => {
    const { cm, bm } = await makePgComponents(pool);
    const uid = "00000000-0000-0000-0000-000000000005";
    const paymentId = "py_refund_clawback";
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_cus_refund",
      eventType: "customer.created",
      occurredAt: new Date().toISOString(),
      accountId: uid,
      customer: { providerCustomerId: "cus_refund_test" },
    });
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_pay_refund",
      eventType: "payment.succeeded",
      occurredAt: new Date().toISOString(),
      accountId: uid,
      customer: { providerCustomerId: "cus_refund_test" },
      payment: {
        providerPaymentId: paymentId,
        amountMinor: 2000,
        taxMinor: 0,
        currency: "USD",
        refs: { productId: "prod_topup", priceId: PRICE_ID_TOPUP },
        purpose: "credit_topup",
        status: "succeeded",
      },
    });
    const balanceAfterGrant = await cm.getBalance(uid);
    expect(balanceAfterGrant.balance.toString()).toBe("2000");

    const result = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_refund_1",
      eventType: "refund.created",
      occurredAt: new Date().toISOString(),
      accountId: uid,
      customer: { providerCustomerId: "cus_refund_test" },
      refund: {
        providerRefundId: "refund_1",
        providerPaymentId: paymentId,
        amountMinor: 2000,
        currency: "USD",
        status: "succeeded",
      },
      metadata: { provider_case: "full_clawback" },
    });
    expect(result.handled).toBe(true);
    const balanceAfterRefund = await cm.getBalance(uid);
    expect(balanceAfterRefund.balance.toString()).toBe("0");
    const refundAudit = await pool.query(
      `SELECT metadata
       FROM bursar.billing_refunds
       WHERE provider = $1 AND provider_refund_id = $2`,
      [PROVIDER, "refund_1"],
    );
    expect(refundAudit.rows[0]?.metadata).toEqual({
      provider_case: "full_clawback",
    });
  });

  it("records failed and canceled refunds after a separate full refund", async () => {
    const { cm, bm } = await makePgComponents(pool);
    const base = { provider: PROVIDER, occurredAt: TEST_INSTANT, accountId: USER_ID };
    expect(
      (
        await bm.ingestBillingEvent({
          ...base,
          eventId: "evt_refund_order_payment",
          eventType: "payment.succeeded",
          payment: {
            providerPaymentId: "pay_refund_order",
            amountMinor: 1000,
            taxMinor: 0,
            currency: "USD",
            purpose: "credit_topup",
            status: "succeeded",
            refs: { priceId: PRICE_ID_TOPUP },
          },
        })
      ).handled,
    ).toBe(true);
    const refund = { providerPaymentId: "pay_refund_order", amountMinor: 1000, currency: "USD" };
    expect(
      (
        await bm.ingestBillingEvent({
          ...base,
          eventId: "evt_refund_order_success",
          eventType: "refund.created",
          refund: { ...refund, providerRefundId: "refund_order_success", status: "succeeded" },
        })
      ).handled,
    ).toBe(true);
    for (const status of ["failed", "canceled"] as const) {
      expect(
        await bm.ingestBillingEvent({
          ...base,
          eventId: `evt_refund_order_${status}`,
          eventType: "refund.updated",
          refund: { ...refund, providerRefundId: `refund_order_${status}`, status },
        }),
      ).toEqual({ handled: true, action: "refund_recorded" });
    }
    expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("0");
    const overRefund = await bm.ingestBillingEvent({
      ...base,
      eventId: "evt_refund_order_pending",
      eventType: "refund.created",
      refund: { ...refund, providerRefundId: "refund_order_pending", status: "pending" },
    });
    expect(overRefund.handled).toBe(false);
  });

  it("acknowledges a refund whose proportional credit amount rounds to zero", async () => {
    const { cm, bm } = await makePgComponents(pool);
    await cm.catalog.publishAndActivate({
      ...PRICING_DICT,
      commerce: {
        ...PRICING_DICT.commerce,
        offers: {
          ...PRICING_DICT.commerce.offers,
          standard_topup: {
            ...PRICING_DICT.commerce.offers.standard_topup,
            credits_per_unit: "0.000001",
          },
        },
      },
    });
    const payment = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_tiny_payment",
      eventType: "payment.succeeded",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      payment: {
        providerPaymentId: "pay_tiny",
        amountMinor: 1000,
        taxMinor: 0,
        currency: "USD",
        purpose: "credit_topup",
        status: "succeeded",
        refs: { priceId: PRICE_ID_TOPUP },
      },
    });
    expect(payment.handled).toBe(true);
    const refund = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_tiny_refund",
      eventType: "refund.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      refund: {
        providerRefundId: "refund_tiny",
        providerPaymentId: "pay_tiny",
        amountMinor: 1,
        currency: "USD",
        status: "succeeded",
      },
    });
    expect(refund).toEqual({ handled: true, action: "refund_recorded" });
    expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("0.000001");
  });

  it("partial refund rounds the credit clawback to six decimal places", async () => {
    const { cm, bm } = await makePgComponents(pool);
    const preciseConfig = structuredClone(PRICING_DICT);
    preciseConfig.commerce!.offers.standard_topup.credits_per_unit = "1234.567891";
    await cm.catalog.publishAndActivate(preciseConfig);

    const uid = USER_ID5;
    const paymentId = "py_refund_partial_precision";
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_pay_refund_partial_precision",
      eventType: "payment.succeeded",
      occurredAt: new Date().toISOString(),
      accountId: uid,
      payment: {
        providerPaymentId: paymentId,
        amountMinor: 1000,
        taxMinor: 0,
        currency: "USD",
        refs: { productId: "prod_topup", priceId: PRICE_ID_TOPUP },
        purpose: "credit_topup",
        status: "succeeded",
      },
    });
    expect((await cm.getBalance(uid)).balance.toString()).toBe("1234.567891");

    const result = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_refund_partial_precision",
      eventType: "refund.created",
      occurredAt: new Date().toISOString(),
      accountId: uid,
      refund: {
        providerRefundId: "refund_partial_precision",
        providerPaymentId: paymentId,
        amountMinor: 1,
        currency: "USD",
        status: "succeeded",
      },
    });
    expect(result.handled).toBe(true);
    expect((await cm.getBalance(uid)).balance.toString()).toBe("1233.333323");

    const allocation = await pool.query(
      `SELECT allocation.credit_amount, COUNT(ledger.id)::int AS ledger_count
       FROM bursar.billing_refund_grants AS allocation
       JOIN bursar.billing_refunds AS refund ON refund.id = allocation.refund_id
       JOIN bursar.credit_ledger_entries AS ledger ON ledger.id = allocation.ledger_entry_id
       WHERE refund.provider = $1 AND refund.provider_refund_id = $2
       GROUP BY allocation.credit_amount`,
      [PROVIDER, "refund_partial_precision"],
    );
    expect(allocation.rows).toEqual([{ credit_amount: "1.234568", ledger_count: 1 }]);
  });

  it("duplicate refund identity with a new event id replays one clawback", async () => {
    const { cm, bm } = await makePgComponents(pool);
    const uid = USER_ID4;
    const paymentId = "py_refund_duplicate_identity";
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_pay_refund_duplicate_identity",
      eventType: "payment.succeeded",
      occurredAt: new Date().toISOString(),
      accountId: uid,
      payment: {
        providerPaymentId: paymentId,
        amountMinor: 2000,
        taxMinor: 0,
        currency: "USD",
        refs: { productId: "prod_topup", priceId: PRICE_ID_TOPUP },
        purpose: "credit_topup",
        status: "succeeded",
      },
    });
    const refund = {
      providerRefundId: "refund_duplicate_identity",
      providerPaymentId: paymentId,
      amountMinor: 2000,
      currency: "USD",
      status: "succeeded" as const,
    };
    const first = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_refund_duplicate_identity_1",
      eventType: "refund.created",
      occurredAt: new Date().toISOString(),
      accountId: uid,
      refund,
    });
    const second = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_refund_duplicate_identity_2",
      eventType: "refund.created",
      occurredAt: new Date().toISOString(),
      accountId: uid,
      refund,
    });
    expect(first.handled).toBe(true);
    expect(second).toMatchObject({ handled: true, action: "refund_clawback" });
    expect((await cm.getBalance(uid)).balance.toString()).toBe("0");

    const counts = await pool.query(
      `SELECT
         (SELECT COUNT(*)::int FROM bursar.billing_refunds
          WHERE provider = $1 AND provider_refund_id = $2) AS refund_count,
         (SELECT COUNT(*)::int FROM bursar.billing_refund_grants AS allocation
          JOIN bursar.billing_refunds AS refund ON refund.id = allocation.refund_id
          WHERE refund.provider = $1 AND refund.provider_refund_id = $2) AS allocation_count,
         (SELECT COUNT(*)::int FROM bursar.credit_ledger_entries AS ledger
          JOIN bursar.credit_accounts AS account ON account.id = ledger.account_id
          WHERE account.subject_id = $3 AND ledger.kind = 'refund_clawback') AS ledger_count`,
      [PROVIDER, "refund_duplicate_identity", uid],
    );
    expect(counts.rows[0]).toEqual({
      refund_count: 1,
      allocation_count: 1,
      ledger_count: 1,
    });
  });

  it("concurrent distinct refund events with one provider identity claw back once", async () => {
    const { cm, bm } = await makePgComponents(pool);
    const uid = USER_ID;
    const paymentId = "py_refund_concurrent_identity";
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_pay_refund_concurrent_identity",
      eventType: "payment.succeeded",
      occurredAt: new Date().toISOString(),
      accountId: uid,
      payment: {
        providerPaymentId: paymentId,
        amountMinor: 2000,
        taxMinor: 0,
        currency: "USD",
        refs: { productId: "prod_topup", priceId: PRICE_ID_TOPUP },
        purpose: "credit_topup",
        status: "succeeded",
      },
    });

    const workers = Array.from(
      { length: 12 },
      () => new pg.Pool({ connectionString: DATABASE_URL!, max: 1 }),
    );
    const refund = {
      providerRefundId: "refund_concurrent_identity",
      providerPaymentId: paymentId,
      amountMinor: 2000,
      currency: "USD",
      status: "succeeded" as const,
    };
    try {
      const results = await Promise.all(
        workers.map((worker, index) => {
          const localStore = new PostgresBillingStore({
            postgres: worker,
            tenantId: TEST_TENANT_ID,
            providerEnvironment: "test",
          });
          const localBilling = new BillingService(localStore);
          return localBilling.ingestBillingEvent({
            provider: PROVIDER,
            eventId: `evt_refund_concurrent_identity_${index}`,
            eventType: "refund.created",
            occurredAt: new Date(Date.now() + index).toISOString(),
            accountId: uid,
            refund,
          });
        }),
      );
      expect(results).toHaveLength(workers.length);
      expect(results.every((result) => result.handled && result.action === "refund_clawback")).toBe(
        true,
      );
      expect((await cm.getBalance(uid)).balance.toString()).toBe("0");

      const counts = await pool.query(
        `SELECT
           (SELECT COUNT(*)::int FROM bursar.billing_refunds
            WHERE provider = $1 AND provider_refund_id = $2) AS refund_count,
           (SELECT COUNT(*)::int FROM bursar.billing_refund_grants AS allocation
            JOIN bursar.billing_refunds AS refund ON refund.id = allocation.refund_id
            WHERE refund.provider = $1 AND refund.provider_refund_id = $2) AS allocation_count,
           (SELECT COUNT(*)::int FROM bursar.credit_ledger_entries AS ledger
            JOIN bursar.credit_accounts AS account ON account.id = ledger.account_id
            WHERE account.subject_id = $3 AND ledger.kind = 'refund_clawback') AS ledger_count`,
        [PROVIDER, refund.providerRefundId, uid],
      );
      expect(counts.rows[0]).toEqual({
        refund_count: 1,
        allocation_count: 1,
        ledger_count: 1,
      });
    } finally {
      await Promise.all(workers.map((worker) => worker.end()));
    }
  }, 30000);

  it.each([
    ["inclusive", 900, "USD", true],
    ["exclusive", 1000, "USD", true],
    ["unspecified", 1000, "USD", true],
    ["inclusive", 900, "EUR", false],
  ] as const)(
    "validates a %s top-up price in its catalog currency",
    async (taxBehavior, amountMinor, currency, valid) => {
      const { cm, bm } = await makePgComponents(pool);
      const config: BursarConfigData = structuredClone(PRICING_DICT);
      if (!config.commerce?.offers) throw new Error("expected commerce configuration");
      config.commerce.offers.standard_topup!.price.tax_behavior = taxBehavior;
      await cm.catalog.publishAndActivate(config);
      const result = await bm.ingestBillingEvent({
        provider: PROVIDER,
        eventId: "evt_tax_behavior",
        eventType: "payment.succeeded",
        occurredAt: "2026-01-01T00:00:00Z",
        accountId: USER_ID,
        payment: {
          providerPaymentId: "py_tax_behavior",
          amountMinor,
          taxMinor: 100,
          currency,
          refs: { priceId: PRICE_ID_TOPUP },
          purpose: "credit_topup",
          status: "succeeded",
        },
      });
      expect(result).toEqual(
        valid
          ? { handled: true, action: "payment_succeeded" }
          : { handled: false, error: "topup_currency_mismatch" },
      );
      expect((await cm.getBalance(USER_ID)).balance.toString()).toBe(valid ? "1000" : "0");
    },
  );

  it("allocates gross refunds proportionally over a taxed top-up", async () => {
    const { cm, bm } = await makePgComponents(pool);
    const paymentId = "py_taxed_refund";
    expect(
      await bm.ingestBillingEvent({
        provider: PROVIDER,
        eventId: "evt_taxed_payment",
        eventType: "payment.succeeded",
        occurredAt: "2026-01-01T00:00:00Z",
        accountId: USER_ID,
        payment: {
          providerPaymentId: paymentId,
          amountMinor: 1000,
          taxMinor: 100,
          currency: "USD",
          refs: { priceId: PRICE_ID_TOPUP },
          purpose: "credit_topup",
          status: "succeeded",
        },
      }),
    ).toMatchObject({ handled: true });
    for (const [index, expectedBalance] of ["500", "0"].entries()) {
      expect(
        await bm.ingestBillingEvent({
          provider: PROVIDER,
          eventId: `evt_taxed_refund_${index}`,
          eventType: "refund.created",
          occurredAt: `2026-01-0${index + 2}T00:00:00Z`,
          accountId: USER_ID,
          refund: {
            providerRefundId: `re_taxed_${index}`,
            providerPaymentId: paymentId,
            amountMinor: 550,
            currency: "USD",
            status: "succeeded",
          },
        }),
      ).toEqual({ handled: true, action: "refund_clawback" });
      expect((await cm.getBalance(USER_ID)).balance.toString()).toBe(expectedBalance);
    }
  });

  it("includes zero-rounded refunds in cumulative credit clawbacks", async () => {
    const { cm, bm } = await makePgComponents(pool);
    const config = structuredClone(PRICING_DICT);
    config.commerce.offers.standard_topup.price.amount_minor = 3;
    config.commerce.offers.standard_topup.credits_per_unit = "0.000001";
    await cm.catalog.publishAndActivate(config);
    expect(
      await bm.ingestBillingEvent({
        provider: PROVIDER,
        eventId: "evt_micro_payment",
        eventType: "payment.succeeded",
        occurredAt: "2026-01-01T00:00:00Z",
        accountId: USER_ID,
        payment: {
          providerPaymentId: "py_micro",
          amountMinor: 3,
          taxMinor: 0,
          currency: "USD",
          refs: { priceId: PRICE_ID_TOPUP },
          purpose: "credit_topup",
          status: "succeeded",
        },
      }),
    ).toMatchObject({ handled: true });
    for (let index = 0; index < 3; index++) {
      expect(
        await bm.ingestBillingEvent({
          provider: PROVIDER,
          eventId: `evt_micro_refund_${index}`,
          eventType: "refund.created",
          occurredAt: `2026-01-0${index + 2}T00:00:00Z`,
          accountId: USER_ID,
          refund: {
            providerRefundId: `re_micro_${index}`,
            providerPaymentId: "py_micro",
            amountMinor: 1,
            currency: "USD",
            status: "succeeded",
          },
        }),
      ).toEqual({ handled: true, action: index === 1 ? "refund_clawback" : "refund_recorded" });
    }
    expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("0");
    expect(
      (
        await pool.query(
          `SELECT refund.amount_minor, allocation.credit_amount
           FROM bursar.billing_refund_grants AS allocation
           JOIN bursar.billing_refunds AS refund
             ON refund.tenant_id = allocation.tenant_id AND refund.id = allocation.refund_id
           ORDER BY allocation.credit_amount`,
        )
      ).rows,
    ).toEqual([
      { amount_minor: "1", credit_amount: "0.000000" },
      { amount_minor: "1", credit_amount: "0.000000" },
      { amount_minor: "1", credit_amount: "0.000001" },
    ]);
  });

  it("cumulative partial refunds reach an exact six-decimal full clawback", async () => {
    const { cm, bm } = await makePgComponents(pool);
    const preciseConfig = structuredClone(PRICING_DICT);
    preciseConfig.commerce!.offers.standard_topup.credits_per_unit = "1234.567892";
    await cm.catalog.publishAndActivate(preciseConfig);

    const uid = USER_ID2;
    const paymentId = "py_refund_cumulative_precision";
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_pay_refund_cumulative_precision",
      eventType: "payment.succeeded",
      occurredAt: new Date().toISOString(),
      accountId: uid,
      payment: {
        providerPaymentId: paymentId,
        amountMinor: 1000,
        taxMinor: 0,
        currency: "USD",
        refs: { productId: "prod_topup", priceId: PRICE_ID_TOPUP },
        purpose: "credit_topup",
        status: "succeeded",
      },
    });
    expect((await cm.getBalance(uid)).balance.toString()).toBe("1234.567892");

    const refunds = [
      { amountMinor: 333, creditAmount: "411.111108" },
      { amountMinor: 333, creditAmount: "411.111108" },
      { amountMinor: 334, creditAmount: "412.345676" },
    ];
    for (const [index, expected] of refunds.entries()) {
      const result = await bm.ingestBillingEvent({
        provider: PROVIDER,
        eventId: `evt_refund_cumulative_precision_${index}`,
        eventType: "refund.created",
        occurredAt: new Date(Date.now() + index).toISOString(),
        accountId: uid,
        refund: {
          providerRefundId: `refund_cumulative_precision_${index}`,
          providerPaymentId: paymentId,
          amountMinor: expected.amountMinor,
          currency: "USD",
          status: "succeeded",
        },
      });
      expect(result).toEqual({ handled: true, action: "refund_clawback" });
    }

    expect((await cm.getBalance(uid)).balance.toString()).toBe("0");
    const allocations = await pool.query(
      `SELECT refund.amount_minor, allocation.credit_amount
       FROM bursar.billing_refund_grants AS allocation
       JOIN bursar.billing_refunds AS refund ON refund.id = allocation.refund_id
       WHERE refund.provider = $1 AND refund.payment_id = (
         SELECT id FROM bursar.billing_payments
         WHERE provider = $1 AND provider_payment_id = $2
       )
       ORDER BY refund.amount_minor, refund.provider_refund_id`,
      [PROVIDER, paymentId],
    );
    expect(allocations.rows).toEqual([
      { amount_minor: "333", credit_amount: "411.111108" },
      { amount_minor: "333", credit_amount: "411.111108" },
      { amount_minor: "334", credit_amount: "412.345676" },
    ]);
    const ledger = await pool.query(
      `SELECT COUNT(*)::int AS ledger_count, COALESCE(SUM(amount), 0)::text AS clawback_total
       FROM bursar.credit_ledger_entries AS entry
       JOIN bursar.credit_accounts AS account ON account.id = entry.account_id
       WHERE account.subject_id = $1 AND entry.kind = 'refund_clawback'`,
      [uid],
    );
    expect(ledger.rows[0]).toEqual({
      ledger_count: 3,
      clawback_total: "-1234.567892",
    });
  });

  it("pending refund records no clawback until succeeded, then replay stays idempotent", async () => {
    const { cm, bm } = await makePgComponents(pool);
    const uid = USER_ID3;
    const paymentId = "py_refund_pending_lifecycle";
    const refundId = "refund_pending_lifecycle";
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_pay_refund_pending_lifecycle",
      eventType: "payment.succeeded",
      occurredAt: new Date().toISOString(),
      accountId: uid,
      payment: {
        providerPaymentId: paymentId,
        amountMinor: 1000,
        taxMinor: 0,
        currency: "USD",
        refs: { productId: "prod_topup", priceId: PRICE_ID_TOPUP },
        purpose: "credit_topup",
        status: "succeeded",
      },
    });
    const pending = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_refund_pending_lifecycle_created",
      eventType: "refund.created",
      occurredAt: "2025-01-01T00:00:00.000Z",
      accountId: uid,
      refund: {
        providerRefundId: refundId,
        providerPaymentId: paymentId,
        amountMinor: 1000,
        currency: "USD",
        status: "pending",
      },
    });
    expect(pending).toEqual({ handled: true, action: "refund_recorded" });
    expect((await cm.getBalance(uid)).balance.toString()).toBe("1000");
    const pendingCounts = await pool.query(
      `SELECT
         (SELECT status FROM bursar.billing_refunds
          WHERE provider = $1 AND provider_refund_id = $2) AS status,
         (SELECT COUNT(*)::int FROM bursar.billing_refund_grants AS allocation
          JOIN bursar.billing_refunds AS refund ON refund.id = allocation.refund_id
          WHERE refund.provider = $1 AND refund.provider_refund_id = $2) AS allocation_count`,
      [PROVIDER, refundId],
    );
    expect(pendingCounts.rows[0]).toEqual({
      status: "pending",
      allocation_count: 0,
    });

    const succeeded = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_refund_pending_lifecycle_succeeded",
      eventType: "refund.updated",
      occurredAt: "2025-01-02T00:00:00.000Z",
      accountId: uid,
      refund: {
        providerRefundId: refundId,
        providerPaymentId: paymentId,
        amountMinor: 1000,
        currency: "USD",
        status: "succeeded",
      },
    });
    expect(succeeded).toEqual({ handled: true, action: "refund_clawback" });
    expect((await cm.getBalance(uid)).balance.toString()).toBe("0");

    for (const [suffix, occurredAt] of [
      ["same", "2025-01-02T00:00:00.000Z"],
      ["later", "2025-01-04T00:00:00.000Z"],
    ] as const) {
      expect(
        await bm.ingestBillingEvent({
          provider: PROVIDER,
          eventId: `evt_refund_failure_${suffix}`,
          eventType: "refund.failed",
          occurredAt,
          accountId: uid,
          refund: {
            providerRefundId: refundId,
            providerPaymentId: paymentId,
            amountMinor: 1000,
            currency: "USD",
            status: "failed",
          },
        }),
      ).toEqual({ handled: true, action: "refund_recorded" });
    }
    expect((await cm.getBalance(uid)).balance.toString()).toBe("0");
    expect(
      (
        await pool.query(
          "SELECT status FROM bursar.billing_refunds WHERE provider_refund_id = $1",
          [refundId],
        )
      ).rows,
    ).toEqual([{ status: "succeeded" }]);

    const replay = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_refund_pending_lifecycle_replay",
      eventType: "refund.updated",
      occurredAt: "2025-01-03T00:00:00.000Z",
      accountId: uid,
      refund: {
        providerRefundId: refundId,
        providerPaymentId: paymentId,
        amountMinor: 1000,
        currency: "USD",
        status: "succeeded",
      },
    });
    expect(replay).toEqual({ handled: true, action: "refund_clawback" });
    const finalCounts = await pool.query(
      `SELECT
         (SELECT COUNT(*)::int FROM bursar.billing_refunds
          WHERE provider = $1 AND provider_refund_id = $2) AS refund_count,
         (SELECT COUNT(*)::int FROM bursar.billing_refund_grants AS allocation
          JOIN bursar.billing_refunds AS refund ON refund.id = allocation.refund_id
          WHERE refund.provider = $1 AND refund.provider_refund_id = $2) AS allocation_count,
         (SELECT COUNT(*)::int FROM bursar.credit_ledger_entries AS entry
          JOIN bursar.credit_accounts AS account ON account.id = entry.account_id
          WHERE account.subject_id = $3 AND entry.kind = 'refund_clawback') AS ledger_count`,
      [PROVIDER, refundId, uid],
    );
    expect(finalCounts.rows[0]).toEqual({
      refund_count: 1,
      allocation_count: 1,
      ledger_count: 1,
    });
  });

  it("over-refund delivery is rejected without a second credit mutation", async () => {
    const { cm, bm } = await makePgComponents(pool);
    const uid = USER_ID3;
    const paymentId = "py_refund_overallocation";
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_pay_refund_overallocation",
      eventType: "payment.succeeded",
      occurredAt: new Date().toISOString(),
      accountId: uid,
      payment: {
        providerPaymentId: paymentId,
        amountMinor: 2000,
        taxMinor: 0,
        currency: "USD",
        refs: { productId: "prod_topup", priceId: PRICE_ID_TOPUP },
        purpose: "credit_topup",
        status: "succeeded",
      },
    });
    const first = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_refund_overallocation_1",
      eventType: "refund.created",
      occurredAt: new Date().toISOString(),
      accountId: uid,
      refund: {
        providerRefundId: "refund_overallocation_1",
        providerPaymentId: paymentId,
        amountMinor: 1500,
        currency: "USD",
        status: "succeeded",
      },
    });
    const second = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_refund_overallocation_2",
      eventType: "refund.created",
      occurredAt: new Date().toISOString(),
      accountId: uid,
      refund: {
        providerRefundId: "refund_overallocation_2",
        providerPaymentId: paymentId,
        amountMinor: 600,
        currency: "USD",
        status: "succeeded",
      },
    });
    expect(first.handled).toBe(true);
    expect(second.handled).toBe(false);
    expect(second.error).toBeTruthy();
    expect((await cm.getBalance(uid)).balance.toString()).toBe("500");

    const counts = await pool.query(
      `SELECT COUNT(*)::int AS refund_count
       FROM bursar.billing_refunds
       WHERE provider = $1 AND payment_id = (
         SELECT id FROM bursar.billing_payments
         WHERE provider = $1 AND provider_payment_id = $2
       ) AND status = 'succeeded'`,
      [PROVIDER, paymentId],
    );
    expect(counts.rows[0]?.refund_count).toBe(1);
    const ledger = await pool.query(
      `SELECT COUNT(*)::int AS ledger_count
       FROM bursar.credit_ledger_entries AS ledger
       JOIN bursar.credit_accounts AS account ON account.id = ledger.account_id
       WHERE account.subject_id = $1 AND ledger.kind = 'refund_clawback'`,
      [uid],
    );
    expect(ledger.rows[0]?.ledger_count).toBe(1);
  });

  it("cycle grant replace prior", async () => {
    const { cm, bm } = await makePgComponents(pool);
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_cus_cg2",
      eventType: "customer.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID4,
      customer: { providerCustomerId: "cus_cg_replace" },
    });
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_sub_cg2a",
      eventType: "invoice.paid",
      invoice: {
        providerInvoiceId: "invoice_cycle_1",
        status: "paid",
        amountPaidMinor: 5000,
        amountDueMinor: 5000,
        currency: "USD",
      },
      occurredAt: new Date().toISOString(),
      accountId: USER_ID4,
      customer: { providerCustomerId: "cus_cg_replace" },
      subscription: {
        providerSubscriptionId: "sub_cg_replace",
        status: "active",
        periodStart: "2025-06-01T00:00:00Z",
        periodEnd: "2025-07-01T00:00:00Z",
        refs: {
          productId: "prod_cycle_grant",
          priceId: "price_cycle_grant_5000",
        },
        interval: "month",
        intervalCount: 1,
      },
    });
    const balance1 = await cm.getBalance(USER_ID4);
    expect(balance1.balance.toString()).toBe("5000");

    // Renew — should revoke prior cycle_grant and grant new 5000
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_sub_cg2b",
      eventType: "invoice.paid",
      invoice: {
        providerInvoiceId: "invoice_cycle_2",
        status: "paid",
        amountPaidMinor: 5000,
        amountDueMinor: 5000,
        currency: "USD",
      },
      occurredAt: new Date().toISOString(),
      accountId: USER_ID4,
      customer: { providerCustomerId: "cus_cg_replace" },
      subscription: {
        providerSubscriptionId: "sub_cg_replace",
        status: "active",
        periodStart: "2025-07-01T00:00:00Z",
        periodEnd: "2025-08-01T00:00:00Z",
        refs: {
          productId: "prod_cycle_grant",
          priceId: "price_cycle_grant_5000",
        },
        interval: "month",
        intervalCount: 1,
      },
    });
    const balance2 = await cm.getBalance(USER_ID4);
    expect(balance2.balance.toString()).toBe("5000");
  });

  // ── Invoice + Dispute ───────────────────────────────────────────────────

  it("mirrors stored Dodo invoice totals without adding tax again", async () => {
    const { bs, bm } = await makePgComponents(pool);
    await bs.upsertBillingSubscription({
      userId: USER_ID,
      provider: "dodo",
      providerSubscriptionId: "sub_tax",
      offerKey: "pro_monthly",
      status: "active",
      providerUpdatedAt: TEST_INSTANT,
      cancelAtPeriodEnd: false,
    });
    for (const [id, total] of [
      ["old", 399],
      ["new", 471],
    ] as const) {
      const paymentId = `pay_tax_${id}`;
      await bs.upsertBillingPayment({
        provider: "dodo",
        providerPaymentId: paymentId,
        providerInvoiceId: paymentId,
        userId: USER_ID,
        amountMinor: 399,
        taxMinor: 72,
        currency: "USD",
        purpose: "subscription",
        status: "succeeded",
        providerUpdatedAt: TEST_INSTANT,
      });
      await bs.upsertBillingInvoice({
        provider: "dodo",
        providerInvoiceId: paymentId,
        providerSubscriptionId: "sub_tax",
        userId: USER_ID,
        status: "paid",
        amountPaidMinor: total,
        amountDueMinor: total,
        currency: "USD",
        providerUpdatedAt: TEST_INSTANT,
      });
    }
    await bm.ingestBillingEvent({
      provider: "dodo",
      eventId: "evt_tax_actual",
      eventType: "payment.succeeded",
      occurredAt: "2025-06-01T00:00:00Z",
      accountId: USER_ID,
      payment: {
        providerPaymentId: "pay_tax_actual",
        amountMinor: 399,
        taxMinor: 72,
        currency: "USD",
        purpose: "subscription",
        status: "succeeded",
      },
      subscription: {
        providerSubscriptionId: "sub_tax",
        status: "active",
        refs: { productId: "prod_dodo_monthly" },
      },
    });
    const page = await bs.listBillingInvoices(USER_ID);
    expect(page.items.filter((item) => item.provider === "dodo")).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          providerInvoiceId: "pay_tax_actual",
          amountPaidMinor: 471,
          amountDueMinor: 471,
        }),
        expect.objectContaining({
          providerInvoiceId: "pay_tax_old",
          amountPaidMinor: 399,
          amountDueMinor: 399,
        }),
        expect.objectContaining({
          providerInvoiceId: "pay_tax_new",
          amountPaidMinor: 471,
          amountDueMinor: 471,
        }),
      ]),
    );
  });

  it("invoice upsert and dispute upsert", async () => {
    const { bs } = await makePgComponents(pool);
    await bs.upsertBillingSubscription({
      userId: USER_ID,
      provider: PROVIDER,
      providerSubscriptionId: SUB_ID,
      offerKey: "pro_monthly",
      status: "active",
      providerUpdatedAt: "2025-01-01T00:00:00Z",
      cancelAtPeriodEnd: false,
    });
    await bs.upsertBillingPayment({
      provider: PROVIDER,
      providerPaymentId: "py_001",
      providerInvoiceId: "in_001",
      userId: USER_ID,
      amountMinor: 1000,
      taxMinor: 0,
      currency: "USD",
      purpose: "subscription",
      status: "succeeded",
      providerUpdatedAt: TEST_INSTANT,
      metadata: { reconciliation_source: "invoice_test" },
    });
    await bs.upsertBillingInvoice({
      provider: PROVIDER,
      providerInvoiceId: "in_001",
      providerSubscriptionId: SUB_ID,
      userId: USER_ID,
      status: "paid",
      amountPaidMinor: 1000,
      amountDueMinor: 1000,
      currency: "USD",
      periodStart: "2025-06-01T00:00:00Z",
      periodEnd: "2025-07-01T00:00:00Z",
      providerUpdatedAt: TEST_INSTANT,
    });
    await bs.upsertBillingDispute({
      provider: PROVIDER,
      providerDisputeId: "dp_001",
      providerPaymentId: "py_001",
      status: "needs_response",
      reason: "fraudulent",
      providerUpdatedAt: TEST_INSTANT,
    });
    const payResult = await bs.getBillingPayment(PROVIDER, "py_001");
    expect(payResult).not.toBeNull();
    const paymentAudit = await pool.query(
      `SELECT provider_invoice_id, metadata
       FROM bursar.billing_payments
       WHERE provider = $1 AND provider_payment_id = $2`,
      [PROVIDER, "py_001"],
    );
    expect(paymentAudit.rows[0]).toMatchObject({
      provider_invoice_id: "in_001",
      metadata: { reconciliation_source: "invoice_test" },
    });
  });

  // ── Customer reverse lookup ─────────────────────────────────────────────

  it("customer reverse lookup by user id", async () => {
    const { bs, bm } = await makePgComponents(pool);
    await bs.upsertBillingCustomer(PROVIDER, CUSTOMER_ID, USER_ID, "test@example.com");

    const found = await bs.getBillingCustomerByUserId(USER_ID);
    expect(found).not.toBeNull();
    expect(found!.provider).toBe(PROVIDER);
    expect(found!.providerCustomerId).toBe(CUSTOMER_ID);

    const foundScoped = await bs.getBillingCustomerByUserId(USER_ID, PROVIDER);
    expect(foundScoped).not.toBeNull();
    expect(foundScoped!.providerCustomerId).toBe(CUSTOMER_ID);

    const viaManager = await bm.getCustomerByUserId(USER_ID);
    expect(viaManager).not.toBeNull();
    expect(viaManager!.provider).toBe(PROVIDER);
  });

  it("customer reverse lookup not found", async () => {
    const { bs } = await makePgComponents(pool);
    expect(await bs.getBillingCustomerByUserId("00000000-0000-0000-0000-000000000099")).toBeNull();
  });

  // ── Active pricing config ───────────────────────────────────────────────

  it("get active pricing config", async () => {
    const { bs } = await makePgComponents(pool);
    const config = await bs.getActiveCatalogDocument();
    expect(config).toMatchObject({ version: 1 });
  });

  // ── Manager public API ──────────────────────────────────────────────────

  it("manager resolve offer and topup", async () => {
    const { bm } = await makePgComponents(pool);
    const offer = await bm.resolveOffer(PROVIDER, null, PRICE_ID);
    expect(offer).not.toBeNull();
    expect(offer!.offerKey).toBe("pro_monthly");

    const topup = await bm.resolveTopup(PROVIDER, null, PRICE_ID_TOPUP);
    expect(topup).not.toBeNull();
    expect(topup!.topupKey).toBe("standard_topup");
  });

  it("manager upsert customer", async () => {
    const { bm } = await makePgComponents(pool);
    await bm.upsertCustomer(PROVIDER, "cus_manager", USER_ID, "test@example.com");
    const uid = await bm["store"].getBillingCustomer(PROVIDER, "cus_manager");
    expect(uid).toBe(USER_ID);
  });

  // ── Checkout completed ──────────────────────────────────────────────────

  it("checkout completed creates subscription", async () => {
    const { cm, bm } = await makePgComponents(pool);
    const result = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_chk_1",
      eventType: "checkout.completed",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      customer: { providerCustomerId: "cus_chk_test" },
      subscription: {
        providerSubscriptionId: "sub_chk_test",
        status: "active",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    expect(result.handled).toBe(true);
    const plan = await cm.getUserPlan(USER_ID);
    expect(plan.planId).not.toBeNull();
  });

  it.each(["stripe", "dodo"] as const)(
    "records noncycle %s financial events without renewing",
    async (provider) => {
      const { cm, bm, bs } = await makePgComponents(pool);
      await cm.catalog.publishAndActivate({
        ...PRICING_DICT,
        commerce: {
          ...PRICING_DICT.commerce,
          offers: {
            ...PRICING_DICT.commerce.offers,
            cycle_grant_monthly: {
              ...PRICING_DICT.commerce.offers.cycle_grant_monthly,
              providers: {
                ...PRICING_DICT.commerce.offers.cycle_grant_monthly.providers,
                dodo: { type: "dodo_product", product_id: "dodo_cycle" },
              },
            },
          },
        },
      });
      const refs =
        provider === "stripe" ? { priceId: "price_cycle_grant_5000" } : { productId: "dodo_cycle" };
      const created = await bm.ingestBillingEvent({
        provider,
        eventId: `noncycle-created-${provider}`,
        eventType: "subscription.created",
        occurredAt: "2026-01-01T00:00:00Z",
        accountId: USER_ID,
        subscription: {
          providerSubscriptionId: "noncycle-sub",
          status: "active",
          refs,
        },
      });
      expect(created.handled).toBe(true);
      const noncycle = await bm.ingestBillingEvent({
        provider,
        eventId: `noncycle-event-${provider}`,
        eventType: provider === "stripe" ? "invoice.paid" : "payment.succeeded",
        occurredAt: "2027-01-01T00:00:00Z",
        accountId: USER_ID,
        subscription: {
          providerSubscriptionId: "noncycle-sub",
          status: "past_due",
          cyclePayment: false,
          periodEnd: "2028-01-01T00:00:00Z",
        },
        ...(provider === "stripe"
          ? {
              invoice: {
                providerInvoiceId: "noncycle-document",
                status: "paid" as const,
                amountPaidMinor: 100,
                amountDueMinor: 100,
                currency: "USD",
              },
            }
          : {
              payment: {
                providerPaymentId: "noncycle-document",
                amountMinor: 100,
                taxMinor: 0,
                currency: "USD",
                purpose: "subscription" as const,
                status: "succeeded" as const,
              },
            }),
      });
      expect(noncycle.handled).toBe(true);
      const stored = await bs.getBillingSubscription(provider, "noncycle-sub");
      expect(stored).toMatchObject({
        status: "active",
        providerUpdatedAt: "2026-01-01T00:00:00.000Z",
        currentPeriodEnd: null,
      });
      expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("0");
      expect((await bm.listBillingInvoices(USER_ID)).items).toEqual(
        expect.arrayContaining([
          expect.objectContaining({ providerInvoiceId: "noncycle-document" }),
        ]),
      );
      if (provider === "dodo") {
        expect(await bs.getBillingPayment(provider, "noncycle-document")).toMatchObject({
          providerInvoiceId: "noncycle-document",
        });
      }
    },
  );

  it.each(["stripe", "dodo", "paddle"] as const)(
    "keeps %s trial grants deferred until conversion",
    async (provider) => {
      const { cm, bm, bs } = await makePgComponents(pool);
      await cm.catalog.publishAndActivate({
        ...PRICING_DICT,
        commerce: {
          ...PRICING_DICT.commerce,
          providers: { ...PRICING_DICT.commerce.providers, paddle: { type: "paddle" } },
          offers: {
            ...PRICING_DICT.commerce.offers,
            cycle_grant_monthly: {
              ...PRICING_DICT.commerce.offers.cycle_grant_monthly,
              providers: {
                ...PRICING_DICT.commerce.offers.cycle_grant_monthly.providers,
                dodo: { type: "dodo_product", product_id: "dodo_cycle" },
                paddle: { type: "paddle_price", price_id: "paddle_cycle" },
              },
            },
          },
        },
      });
      const refs =
        provider === "dodo"
          ? { productId: "dodo_cycle" }
          : { priceId: provider === "paddle" ? "paddle_cycle" : "price_cycle_grant_5000" };
      let metadata: { checkout_intent_id: string; paddle_transaction_id: string } | undefined;
      if (provider === "paddle") {
        const intent = await bs.createOrGetCheckoutIntent({
          subjectId: USER_ID,
          provider,
          operationKey: "paddle-trial",
          checkoutKind: "subscription",
          productKey: "cycle_grant_monthly",
          requestDigest: "aa".repeat(32),
          expiresAt: new Date(Date.now() + 86400000).toISOString(),
        });
        await bs.updateCheckoutIntent(intent.id, { providerSessionId: "paddle-transaction" });
        metadata = { checkout_intent_id: intent.id, paddle_transaction_id: "paddle-transaction" };
      }
      const common = { provider, accountId: USER_ID };
      const sub = {
        providerSubscriptionId: "trial-sub",
        refs,
        periodStart: "2026-08-01T00:00:00Z",
        periodEnd: "2026-09-01T00:00:00Z",
        trialEnd: "2026-08-20T00:00:00Z",
      };
      expect(
        await bm.ingestBillingEvent({
          ...common,
          eventId: "trial-created",
          eventType: "subscription.created",
          occurredAt: "2026-08-01T00:00:00Z",
          metadata,
          subscription: { ...sub, status: "trialing" },
        }),
      ).toMatchObject({ handled: true });
      const receipt = (id: string, time: string, status: "trialing" | "active"): BillingEvent => ({
        ...common,
        eventId: id,
        eventType: provider === "stripe" ? "invoice.paid" : "payment.succeeded",
        occurredAt: time,
        subscription: { ...sub, status },
        ...(provider === "stripe"
          ? {
              invoice: {
                providerInvoiceId: id,
                status: "paid",
                amountPaidMinor: 5000,
                amountDueMinor: 5000,
                currency: "USD",
              },
            }
          : {
              payment: {
                providerPaymentId: id,
                amountMinor: 5000,
                taxMinor: 0,
                currency: "USD",
                purpose: "subscription",
                status: "succeeded",
              },
            }),
      });
      expect(
        await bm.ingestBillingEvent(receipt("trial-receipt", "2026-08-02T00:00:00Z", "trialing")),
      ).toMatchObject({ handled: true });
      expect((await bs.getBillingSubscription(provider, "trial-sub"))?.status).toBe("trialing");
      expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("0");
      expect(
        await bm.ingestBillingEvent(receipt("trial-converted", "2026-08-10T00:00:00Z", "active")),
      ).toMatchObject({ handled: true });
      expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("5000");
      expect(
        new Date((await bs.getBillingSubscription(provider, "trial-sub"))!.trialEnd!).toISOString(),
      ).toBe("2026-08-10T00:00:00.000Z");
    },
  );

  it("reconciles a subscription payment, cycle grant, and invoice together", async () => {
    const { cm, bm } = await makePgComponents(pool);
    await cm.catalog.publishAndActivate({
      ...PRICING_DICT,
      commerce: {
        ...PRICING_DICT.commerce,
        offers: {
          ...PRICING_DICT.commerce.offers,
          cycle_grant_monthly: {
            ...PRICING_DICT.commerce.offers.cycle_grant_monthly,
            providers: {
              ...PRICING_DICT.commerce.offers.cycle_grant_monthly.providers,
              dodo: { type: "dodo_product", product_id: "dodo_cycle" },
            },
          },
        },
      },
    });
    const subscriptionId = "sub_payment_invoice_history";
    await bm.ingestBillingEvent({
      provider: "dodo",
      eventId: "evt_payment_invoice_subscription",
      eventType: "subscription.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: subscriptionId,
        status: "active",
        refs: { productId: "dodo_cycle" },
      },
    });

    const result = await bm.ingestBillingEvent({
      provider: "dodo",
      eventId: "evt_payment_invoice_succeeded",
      eventType: "payment.succeeded",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      payment: {
        providerPaymentId: "py_payment_invoice_history",
        amountMinor: 5000,
        taxMinor: 0,
        currency: "USD",
        purpose: "subscription",
        status: "succeeded",
      },
      subscription: {
        providerSubscriptionId: subscriptionId,
        status: "active",
        refs: { productId: "dodo_cycle" },
      },
    });

    expect(result).toMatchObject({
      handled: true,
      action: "payment_succeeded",
    });
    expect((await bm.listBillingInvoices(USER_ID)).items).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          providerInvoiceId: "py_payment_invoice_history",
          status: "paid",
          amountPaidMinor: 5000,
        }),
      ]),
    );
    expect((await cm.getUserPlan(USER_ID)).planKey).toBe("pro");
    expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("5000");

    // Period details do not affect the immutable payment identity.
    const periodEnd = "2026-12-31T00:00:00Z";
    const detailed = await bm.ingestBillingEvent({
      provider: "dodo",
      eventId: "evt_payment_invoice_period",
      eventType: "payment.succeeded",
      occurredAt: new Date(Date.now() + 1000).toISOString(),
      accountId: USER_ID,
      payment: {
        providerPaymentId: "py_payment_invoice_history",
        amountMinor: 5000,
        taxMinor: 0,
        currency: "USD",
        purpose: "subscription",
        status: "succeeded",
      },
      subscription: {
        providerSubscriptionId: subscriptionId,
        status: "active",
        periodEnd,
        refs: { productId: "dodo_cycle" },
      },
    });
    expect(detailed.handled).toBe(true);
    const renewal = await bm.ingestBillingEvent({
      provider: "dodo",
      eventId: "evt_payment_invoice_renewal",
      eventType: "subscription.renewed",
      occurredAt: new Date(Date.now() + 2000).toISOString(),
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: subscriptionId,
        status: "active",
        periodEnd,
        refs: { productId: "dodo_cycle" },
      },
    });
    expect(renewal.handled).toBe(true);
    expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("5000");
    const next = await bm.ingestBillingEvent({
      provider: "dodo",
      eventId: "evt_payment_invoice_next",
      eventType: "payment.succeeded",
      occurredAt: new Date(Date.now() + 3000).toISOString(),
      accountId: USER_ID,
      payment: {
        providerPaymentId: "py_payment_invoice_next",
        amountMinor: 5000,
        taxMinor: 0,
        currency: "USD",
        purpose: "subscription",
        status: "succeeded",
      },
      subscription: {
        providerSubscriptionId: subscriptionId,
        status: "active",
      },
    });
    expect(next.handled).toBe(true);
    const grants = await pool.query(
      "SELECT count(*)::int AS count, count(payment_id)::int AS linked FROM bursar.billing_credit_grants WHERE subject_id=$1 AND subscription_id IS NOT NULL",
      [USER_ID],
    );
    expect(grants.rows[0]).toMatchObject({ count: 2, linked: 2 });
  });

  it("checkout completed without subscription", async () => {
    const { bm } = await makePgComponents(pool);
    const result = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_chk_2",
      eventType: "checkout.completed",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      customer: { providerCustomerId: "cus_chk2" },
    });
    expect(result.action).toBe("checkout_completed");
  });

  // ── Subscription activated ──────────────────────────────────────────────

  it("subscription activated provisions plan", async () => {
    const { cm, bm } = await makePgComponents(pool);
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_act_1",
      eventType: "subscription.activated",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      customer: { providerCustomerId: "cus_act" },
      subscription: {
        providerSubscriptionId: "sub_act",
        status: "active",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    expect((await cm.getUserPlan(USER_ID)).planId).not.toBeNull();
  });

  // ── Cancellation schedule + unschedule ──────────────────────────────────

  it("persists cancellation tombstones for previously unseen subscriptions", async () => {
    const { bm, bs } = await makePgComponents(pool);
    const result = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_cancel_unknown_with_refs",
      eventType: "subscription.canceled",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: "sub_cancel_unknown_with_refs",
        status: "canceled",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });

    expect(result).toEqual({ handled: true, action: "subscription_canceled" });
    await expect(
      bs.getBillingSubscription(PROVIDER, "sub_cancel_unknown_with_refs"),
    ).resolves.toMatchObject({
      status: "canceled",
      offerKey: "pro_monthly",
    });
  });

  it("fails an unknown cancellation that cannot be persisted safely", async () => {
    const { bm, bs } = await makePgComponents(pool);
    const result = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_cancel_unknown_without_refs",
      eventType: "subscription.canceled",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: "sub_cancel_unknown_without_refs",
        status: "canceled",
      },
    });

    expect(result.handled).toBe(false);
    expect(result.error).toBe("billing_event_processing_failed:STORE_ERROR");
    await expect(
      bs.getBillingSubscription(PROVIDER, "sub_cancel_unknown_without_refs"),
    ).resolves.toBeNull();
  });

  it("subscription cancellation scheduled and unscheduled", async () => {
    const { bm } = await makePgComponents(pool);
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_cs_1",
      eventType: "subscription.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: "sub_cs_test",
        status: "active",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    const schedResult = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_cs_2",
      eventType: "subscription.cancellation_scheduled",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      subscription: { providerSubscriptionId: "sub_cs_test" },
    });
    expect(schedResult.action).toBe("cancellation_scheduled");

    const unschedResult = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_cs_3",
      eventType: "subscription.cancellation_unscheduled",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      subscription: { providerSubscriptionId: "sub_cs_test" },
    });
    expect(unschedResult.action).toBe("cancellation_unscheduled");
  });

  // ── Subscription expired ────────────────────────────────────────────────

  it("subscription expired revokes plan", async () => {
    const { cm, bm } = await makePgComponents(pool);
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_exp_1",
      eventType: "subscription.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID5,
      subscription: {
        providerSubscriptionId: "sub_exp_test",
        status: "active",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_exp_2",
      eventType: "subscription.expired",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID5,
      subscription: { providerSubscriptionId: "sub_exp_test" },
    });
    expect((await cm.getUserPlan(USER_ID5)).planKey).toBe("free");
  });

  // ── Payment failed ──────────────────────────────────────────────────────

  it("keeps a settled payment and subscription active when a failure arrives later", async () => {
    const { cm, bs } = await makePgComponents(pool);
    const callback = vi.fn();
    const bm = new BillingService(bs, {
      provisioning: cm,
      eventHandlers: { [BillingEventType.PAYMENT_FAILED]: callback },
    });
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_terminal_sub",
      eventType: "subscription.created",
      occurredAt: "2026-01-01T00:00:00Z",
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: "sub_terminal",
        status: "active",
        refs: { priceId: PRICE_ID },
      },
    });
    const payment = {
      providerPaymentId: "payment_terminal",
      amountMinor: 1000,
      taxMinor: 0,
      currency: "USD",
      purpose: "subscription" as const,
    };
    await bs.upsertBillingPayment({
      provider: PROVIDER,
      userId: USER_ID,
      ...payment,
      status: "succeeded",
      providerUpdatedAt: "2026-01-02T00:00:00Z",
    });
    for (const [id, occurredAt] of [
      ["same", "2026-01-02T00:00:00Z"],
      ["later", "2026-01-03T00:00:00Z"],
      ["older", "2026-01-01T00:00:00Z"],
    ] as const) {
      const failure: BillingEvent = {
        provider: PROVIDER,
        eventId: `evt_terminal_${id}`,
        eventType: "payment.failed",
        occurredAt,
        accountId: USER_ID,
        payment: { ...payment, status: "failed" },
        subscription: { providerSubscriptionId: "sub_terminal" },
      };
      expect(await bm.ingestBillingEvent(failure)).toEqual({
        handled: true,
        action: "stale_payment_event",
      });
      expect(await bm.ingestBillingEvent(failure)).toEqual({
        handled: true,
        action: "duplicate",
      });
    }
    expect(await bs.getBillingPayment(PROVIDER, payment.providerPaymentId)).toMatchObject({
      status: "succeeded",
    });
    expect(await bs.getBillingSubscription(PROVIDER, "sub_terminal")).toMatchObject({
      status: "active",
    });
    expect(callback).not.toHaveBeenCalled();
  });

  it.each(["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"])(
    "accepts success after failure at %s",
    async (successAt) => {
      const { bs } = await makePgComponents(pool);
      const input = {
        provider: PROVIDER,
        providerPaymentId: "py_same_instant",
        userId: USER_ID,
        amountMinor: 1000,
        taxMinor: 0,
        currency: "USD",
        purpose: "subscription" as const,
        providerUpdatedAt: "2026-01-01T00:00:00Z",
      };
      await bs.upsertBillingPayment({ ...input, status: "failed" });
      await bs.upsertBillingPayment({
        ...input,
        status: "succeeded",
        providerUpdatedAt: successAt,
      });
      expect(await bs.getBillingPayment(PROVIDER, input.providerPaymentId)).toMatchObject({
        status: "succeeded",
      });
    },
  );

  it.each(["requires_action", "partially_refunded", "refunded", "disputed"] as const)(
    "preserves and reads the persisted payment state %s",
    async (status) => {
      const { bs, bm } = await makePgComponents(pool);
      const paymentId = `py_state_${status}`;
      await bs.upsertBillingPayment({
        provider: PROVIDER,
        providerPaymentId: paymentId,
        userId: USER_ID,
        amountMinor: 1000,
        taxMinor: 0,
        currency: "USD",
        purpose: "subscription",
        status: status === "requires_action" ? "pending" : "succeeded",
        providerUpdatedAt: "2026-01-01T00:00:00Z",
      });
      const client = await pool.connect();
      try {
        await client.query("BEGIN");
        await client.query("SELECT set_config('bursar.tenant_id', $1, true)", [TEST_TENANT_ID]);
        await client.query("SELECT set_config('bursar.provider_environment', 'test', true)");
        await client.query(
          `SELECT bursar.upsert_billing_payment(
          $1::uuid, $2, $3, 1000, 0, 'USD', 'subscription', $4::bursar.billing_payment_status,
          '2026-01-02T00:00:00Z', NULL, '{}'::jsonb, NULL)`,
          [USER_ID, PROVIDER, paymentId, status],
        );
        await client.query("COMMIT");
      } catch (error) {
        await client.query("ROLLBACK");
        throw error;
      } finally {
        client.release();
      }
      expect(await bs.getBillingPayment(PROVIDER, paymentId)).toMatchObject({ status });
      if (status !== "requires_action") {
        expect(
          await bm.ingestBillingEvent({
            provider: PROVIDER,
            eventId: `evt_state_failed_${status}`,
            eventType: "payment.failed",
            occurredAt: "2026-01-03T00:00:00Z",
            accountId: USER_ID,
            payment: {
              providerPaymentId: paymentId,
              amountMinor: 1000,
              taxMinor: 0,
              currency: "USD",
              purpose: "subscription",
              status: "failed",
            },
          }),
        ).toEqual({ handled: true, action: "stale_payment_event" });
        expect(await bs.getBillingPayment(PROVIDER, paymentId)).toMatchObject({ status });
        for (const occurredAt of ["2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"]) {
          const result = await bm.ingestBillingEvent({
            provider: PROVIDER,
            eventId: `evt_state_success_${status}_${occurredAt}`,
            eventType: "payment.succeeded",
            occurredAt,
            accountId: USER_ID,
            payment: {
              providerPaymentId: paymentId,
              amountMinor: 1000,
              taxMinor: 0,
              currency: "USD",
              purpose: "subscription",
              status: "succeeded",
            },
            subscription: {
              providerSubscriptionId: `sub_state_${status}`,
              refs: { priceId: PRICE_ID },
            },
          });
          expect(result).toEqual({ handled: true, action: "stale_payment_event" });
          expect(await bs.getBillingPayment(PROVIDER, paymentId)).toMatchObject({ status });
          expect(await bs.getBillingSubscription(PROVIDER, `sub_state_${status}`)).toBeNull();
        }
      }
    },
  );

  it("replays a paid top-up after its catalog mapping becomes available", async () => {
    const { cm, bm, bs } = await makePgComponents(pool);
    const event: BillingEvent = {
      provider: PROVIDER,
      eventId: "evt_delayed_mapping",
      eventType: "payment.succeeded",
      occurredAt: "2026-01-02T00:00:00Z",
      accountId: USER_ID,
      payment: {
        providerPaymentId: "payment_delayed_mapping",
        amountMinor: 1000,
        taxMinor: 0,
        currency: "USD",
        purpose: "credit_topup",
        status: "succeeded",
        refs: { priceId: "price_later" },
      },
    };
    expect(await bm.ingestBillingEvent(event)).toEqual({
      handled: false,
      error: "topup_reference_unresolved",
    });
    expect(await bs.getBillingPayment(PROVIDER, "payment_delayed_mapping")).toBeNull();
    const revised = structuredClone(PRICING_DICT);
    revised.commerce.offers.standard_topup.providers.stripe.price_id = "price_later";
    await cm.catalog.publishAndActivate(revised);
    expect(await bm.ingestBillingEvent(event)).toEqual({
      handled: true,
      action: "payment_succeeded",
    });
    expect(await bm.ingestBillingEvent(event)).toEqual({
      handled: true,
      action: "duplicate",
    });
    expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("1000");
  });

  it("payment failed records and preserves grace-period access", async () => {
    const { cm, bs } = await makePgComponents(pool);
    await cm.catalog.publishAndActivate({
      ...PRICING_DICT,
      catalog: { ...PRICING_DICT.catalog, past_due_grace: { unit: "second", count: 1 } },
    });
    const bm = new BillingService(bs, {
      provisioning: cm,
    });
    const now = Date.now();
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_pf_1",
      eventType: "subscription.created",
      occurredAt: new Date(now - 5_000).toISOString(),
      accountId: USER_ID5,
      subscription: {
        providerSubscriptionId: "sub_pf_test",
        status: "active",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    const result = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_pf_2",
      eventType: "payment.failed",
      occurredAt: new Date(now - 2_000).toISOString(),
      accountId: USER_ID5,
      customer: { providerCustomerId: "cus_pf" },
      payment: {
        providerPaymentId: "py_pf",
        amountMinor: 1000,
        taxMinor: 0,
        currency: "USD",
        purpose: "subscription",
        status: "failed",
      },
      subscription: { providerSubscriptionId: "sub_pf_test" },
    });
    expect(result.handled).toBe(true);
    expect((await cm.getUserPlan(USER_ID5)).planId).not.toBeNull();
    const pastDue = await bs.getBillingSubscription(PROVIDER, "sub_pf_test");
    expect(pastDue?.status).toBe("past_due");
    expect(pastDue?.graceEndsAt).not.toBeNull();

    await bm.getUserSubscription(USER_ID5);
    expect((await cm.getUserPlan(USER_ID5)).planKey).toBe("free");
    const expiredGrace = await bs.getBillingSubscription(PROVIDER, "sub_pf_test");
    expect(expiredGrace?.status).toBe("past_due");
    expect(expiredGrace?.graceExpiredAt).not.toBeNull();
    await bm.getUserSubscription(USER_ID5);
    expect((await bs.getBillingSubscription(PROVIDER, "sub_pf_test"))?.graceExpiredAt).toBe(
      expiredGrace?.graceExpiredAt,
    );
    expect(
      await bm.ingestBillingEvent({
        provider: PROVIDER,
        eventId: "evt_pf_recovered",
        eventType: "invoice.paid",
        occurredAt: new Date(now + 1000).toISOString(),
        accountId: USER_ID5,
        subscription: {
          providerSubscriptionId: "sub_pf_test",
          status: "active",
          refs: { priceId: PRICE_ID },
        },
        invoice: {
          providerInvoiceId: "in_pf_recovered",
          status: "paid",
          amountPaidMinor: 1000,
          amountDueMinor: 1000,
          currency: "USD",
        },
      }),
    ).toMatchObject({ handled: true });
    expect((await bs.getBillingSubscription(PROVIDER, "sub_pf_test"))?.graceEndsAt).toBeNull();
    expect((await cm.getUserPlan(USER_ID5)).planId).not.toBeNull();
  });

  it("keeps a declined first subscription payment incomplete and completes the retry", async () => {
    const { bm, bs } = await makePgComponents(pool);
    const intent = await bs.createOrGetCheckoutIntent({
      subjectId: USER_ID,
      provider: PROVIDER,
      operationKey: "declined-first",
      checkoutKind: "subscription",
      productKey: "pro_monthly",
      requestDigest: "aa".repeat(32),
      expiresAt: new Date(Date.now() + 86400000).toISOString(),
    });
    const base = {
      provider: PROVIDER,
      accountId: USER_ID,
      metadata: { checkout_intent_id: intent.id },
    };
    const sub = { providerSubscriptionId: "first-sub", refs: { priceId: PRICE_ID } };
    expect(
      await bm.ingestBillingEvent({
        ...base,
        eventId: "first-sub",
        eventType: "subscription.created",
        occurredAt: "2026-08-20T10:00:00Z",
        subscription: { ...sub, status: "incomplete" },
      }),
    ).toMatchObject({ handled: true });
    expect(
      await bm.ingestBillingEvent({
        ...base,
        eventId: "first-declined",
        eventType: "payment.failed",
        occurredAt: "2026-08-20T10:01:00Z",
        subscription: sub,
        payment: {
          providerPaymentId: "declined",
          amountMinor: 1000,
          taxMinor: 0,
          currency: "USD",
          purpose: "subscription",
          status: "failed",
        },
      }),
    ).toMatchObject({ handled: true });
    expect((await bs.getBillingSubscription(PROVIDER, sub.providerSubscriptionId))?.status).toBe(
      "incomplete",
    );
    expect((await bs.getCheckoutIntent(intent.id, USER_ID))?.status).toBe("failed");
    expect(
      await bm.ingestBillingEvent({
        ...base,
        eventId: "first-retry-paid",
        eventType: "invoice.paid",
        occurredAt: "2026-08-20T10:02:00Z",
        subscription: { ...sub, status: "active" },
        invoice: {
          providerInvoiceId: "retry-invoice",
          status: "paid",
          amountPaidMinor: 1000,
          amountDueMinor: 1000,
          currency: "USD",
        },
      }),
    ).toMatchObject({ handled: true });
    expect((await bs.getBillingSubscription(PROVIDER, sub.providerSubscriptionId))?.status).toBe(
      "active",
    );
    expect((await bs.getCheckoutIntent(intent.id, USER_ID))?.status).toBe("completed");
  });

  it.each(["early response", "unknown outcome"] as const)(
    "settles an early recharge webhook before the provider response (%s)",
    async (mode) => {
      const { cm, bm, bs } = await makePgComponents(pool);
      const config: BursarConfigData = structuredClone(PRICING_DICT);
      if (!config.commerce) throw new Error("expected commerce configuration");
      config.commerce.auto_recharge = {
        eligible_topups: ["standard_topup"],
        balance_below: { minimum: "100", maximum: "5000", default: "1000" },
        quantity: { minimum: 1, maximum: 3, default: 1 },
        limits: {
          max_purchases: 3,
          window: { type: "rolling", duration: { unit: "day", count: 30 } },
          cooldown: { unit: "hour", count: 1 },
        },
      };
      await cm.catalog.publishAndActivate(config);
      await bs.upsertBillingCustomer(PROVIDER, "cus_early_recharge", USER_ID, "early@example.com");
      let webhook: BillingEvent | undefined;
      const provider: PaymentProvider = {
        provider: PROVIDER,
        createCheckoutSession: vi.fn(),
        handleWebhook: vi.fn(),
        listPaymentMethods: vi.fn().mockResolvedValue([{ id: "pm_early", isDefault: true }]),
        chargeSavedPaymentMethod: vi.fn().mockImplementation(async (params) => {
          webhook = {
            provider: PROVIDER,
            eventId: "evt_early_recharge",
            eventType: "payment.succeeded",
            occurredAt: "2026-01-02T00:00:00Z",
            accountId: USER_ID,
            metadata: params.metadata,
            payment: {
              providerPaymentId: "payment_early_recharge",
              amountMinor: 1000,
              taxMinor: 0,
              currency: "USD",
              purpose: "credit_topup",
              status: "succeeded",
              refs: { priceId: PRICE_ID_TOPUP },
            },
          };
          expect(await bm.ingestBillingEvent(webhook!)).toEqual({
            handled: true,
            action: "payment_succeeded",
          });
          expect((await bs.getBillingPayment(PROVIDER, "payment_early_recharge"))?.status).toBe(
            "succeeded",
          );
          expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("1000");
          if (mode === "unknown outcome") throw new Error("provider response lost");
          return {
            providerPaymentId: "payment_early_recharge",
            status: "processing",
            amountMinor: 1000,
            currency: "USD",
          };
        }),
      };
      const enrollment = bm.autoRecharge.enable({
        userId: USER_ID,
        provider,
      });
      if (mode === "unknown outcome") {
        await expect(enrollment).rejects.toThrow("provider response lost");
      } else {
        await enrollment;
      }
      if (!webhook) throw new Error("expected webhook");
      expect(await bm.ingestBillingEvent(webhook)).toEqual({
        handled: true,
        action: "duplicate",
      });
      expect(
        await bm.ingestBillingEvent({
          ...webhook,
          eventId: "evt_early_recharge_late_failure",
          eventType: "payment.failed",
          occurredAt: "2026-01-03T00:00:00Z",
          payment: { ...webhook.payment!, status: "failed" },
        }),
      ).toEqual({ handled: true, action: "stale_payment_event" });
      expect(await bs.getBillingPayment(PROVIDER, "payment_early_recharge")).toMatchObject({
        status: "succeeded",
      });
      expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("1000");
      expect(await bm.ingestBillingEvent(webhook)).toEqual({ handled: true, action: "duplicate" });
      expect(provider.chargeSavedPaymentMethod).toHaveBeenCalledTimes(1);
      expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("1000");
      expect(
        (
          await pool.query(
            "SELECT state FROM bursar.billing_auto_recharge_attempts WHERE subject_id=$1",
            [USER_ID],
          )
        ).rows,
      ).toEqual([{ state: "succeeded" }]);
    },
  );

  it("quotes and retries durable auto-recharge attempts across provider outcomes", async () => {
    const { cm, bm, bs } = await makePgComponents(pool);
    const config: BursarConfigData = structuredClone(PRICING_DICT);
    const commerce = config.commerce;
    if (!commerce) throw new Error("expected commerce configuration");
    commerce.auto_recharge = {
      eligible_topups: ["standard_topup"],
      balance_below: { minimum: "100", maximum: "5000", default: "1000" },
      quantity: { minimum: 1, maximum: 3, default: 1 },
      limits: {
        max_purchases: 3,
        window: { type: "rolling", duration: { unit: "day", count: 30 } },
        cooldown: { unit: "hour", count: 1 },
      },
    };
    await cm.catalog.publishAndActivate(config);

    const outcomes = [
      {
        providerPaymentId: "auto_processing_initial",
        status: "processing" as const,
        amountMinor: 1000,
        currency: "USD",
      },
    ];
    const provider = {
      provider: PROVIDER,
      createCheckoutSession: vi.fn(),
      handleWebhook: vi.fn(),
      listPaymentMethods: vi.fn().mockResolvedValue([
        {
          id: "pm_auto",
          last4: "4242",
          brand: "visa",
          expiryMonth: 12,
          expiryYear: 2030,
          isDefault: true,
        },
      ]),
      previewSavedPaymentCharge: vi.fn().mockResolvedValue({
        amountMinor: 1000,
        currency: "USD",
      }),
      chargeSavedPaymentMethod: vi.fn().mockImplementation(async () => outcomes.shift()),
    } satisfies PaymentProvider;
    await bs.upsertBillingCustomer(PROVIDER, "cus_auto_integration", USER_ID, "auto@example.com");

    await expect(bm.autoRecharge.getStatus({ userId: USER_ID, provider })).resolves.toMatchObject({
      enabled: false,
      state: "disabled",
      decision: "disabled",
    });

    const enabled = await bm.autoRecharge.enable({
      userId: USER_ID,
      provider,
    });
    expect(enabled).toMatchObject({
      enabled: true,
      state: "active",
      decision: "already_processing",
    });
    await expect(
      bm.autoRecharge.processIfNeeded({
        userId: USER_ID,
        provider,
      }),
    ).resolves.toMatchObject({ outcome: "already_processing" });
    await expect(
      bm.autoRecharge.retry({
        userId: USER_ID,
        provider,
      }),
    ).resolves.toMatchObject({ outcome: "already_processing" });
    await expect(
      bm.ingestBillingEvent({
        provider: PROVIDER,
        eventId: "evt_auto_recharge_succeeded",
        eventType: "payment.succeeded",
        occurredAt: new Date().toISOString(),
        accountId: USER_ID,
        metadata: {
          auto_recharge_attempt_id: (
            await pool.query(
              "SELECT id FROM bursar.billing_auto_recharge_attempts WHERE subject_id=$1",
              [USER_ID],
            )
          ).rows[0].id,
        },
        payment: {
          providerPaymentId: "auto_processing_initial",
          amountMinor: 1000,
          taxMinor: 0,
          currency: "USD",
          refs: { productId: "prod_topup", priceId: PRICE_ID_TOPUP },
          purpose: "credit_topup",
          status: "succeeded",
        },
      }),
    ).resolves.toMatchObject({ handled: true, action: "payment_succeeded" });
    expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("1000");
    await expect(
      bm.autoRecharge.processIfNeeded({
        userId: USER_ID,
        provider,
      }),
    ).resolves.toEqual({ outcome: "above_threshold" });

    await bm.autoRecharge.disable(USER_ID);
    await expect(
      bm.autoRecharge.retry({
        userId: USER_ID,
        provider,
      }),
    ).rejects.toThrow("disabled");
  });

  it("retries a failed auto-recharge with a fresh attempt and settles its provider payment", async () => {
    const { cm, bm, bs } = await makePgComponents(pool);
    const config: BursarConfigData = structuredClone(PRICING_DICT);
    const commerce = config.commerce;
    if (!commerce) throw new Error("expected commerce configuration");
    commerce.auto_recharge = {
      eligible_topups: ["standard_topup"],
      balance_below: { minimum: "100", maximum: "5000", default: "1000" },
      quantity: { minimum: 1, maximum: 3, default: 1 },
      limits: {
        max_purchases: 3,
        window: { type: "rolling", duration: { unit: "day", count: 30 } },
        cooldown: { unit: "hour", count: 1 },
      },
    };
    await cm.catalog.publishAndActivate(config);

    const charges = [
      {
        providerPaymentId: "auto_failed_first",
        status: "failed" as const,
        amountMinor: 1000,
        currency: "USD",
      },
      {
        providerPaymentId: "auto_retry_submitted",
        status: "succeeded" as const,
        amountMinor: 1000,
        currency: "USD",
      },
    ];
    const provider = {
      provider: PROVIDER,
      createCheckoutSession: vi.fn(),
      handleWebhook: vi.fn(),
      listPaymentMethods: vi.fn().mockResolvedValue([
        {
          id: "pm_auto_retry",
          last4: "4242",
          brand: "visa",
          expiryMonth: 12,
          expiryYear: 2030,
          isDefault: true,
        },
      ]),
      chargeSavedPaymentMethod: vi.fn().mockImplementation(async () => charges.shift()),
    } satisfies PaymentProvider;
    await bs.upsertBillingCustomer(PROVIDER, "cus_auto_retry", USER_ID2, "retry@example.com");

    await expect(
      bm.autoRecharge.enable({
        userId: USER_ID2,
        provider,
      }),
    ).resolves.toMatchObject({ enabled: true, state: "active" });
    await expect(
      pool.query(
        `SELECT state, failure_code
         FROM bursar.billing_auto_recharge_attempts
         WHERE subject_id = $1
         ORDER BY created_at`,
        [USER_ID2],
      ),
    ).resolves.toMatchObject({
      rows: [{ state: "failed", failure_code: "payment_failed" }],
    });

    await expect(
      bm.autoRecharge.retry({
        userId: USER_ID2,
        provider,
      }),
    ).resolves.toMatchObject({ outcome: "submitted" });
    const attempts = await pool.query(
      `SELECT state, provider_attempt_id
       FROM bursar.billing_auto_recharge_attempts
       WHERE subject_id = $1
       ORDER BY created_at`,
      [USER_ID2],
    );
    expect(attempts.rows).toEqual([
      { state: "failed", provider_attempt_id: "auto_failed_first" },
      { state: "processing", provider_attempt_id: "auto_retry_submitted" },
    ]);

    await expect(
      bm.ingestBillingEvent({
        provider: PROVIDER,
        eventId: "evt_auto_retry_settled",
        eventType: "payment.succeeded",
        occurredAt: new Date().toISOString(),
        accountId: USER_ID2,
        metadata: {
          auto_recharge_attempt_id: (
            await pool.query(
              "SELECT id FROM bursar.billing_auto_recharge_attempts WHERE subject_id=$1 AND provider_attempt_id=$2",
              [USER_ID2, "auto_retry_submitted"],
            )
          ).rows[0].id,
        },
        payment: {
          providerPaymentId: "auto_retry_submitted",
          amountMinor: 1000,
          taxMinor: 0,
          currency: "USD",
          refs: { productId: "prod_topup", priceId: PRICE_ID_TOPUP },
          purpose: "credit_topup",
          status: "succeeded",
        },
      }),
    ).resolves.toMatchObject({ handled: true, action: "payment_succeeded" });
    expect((await cm.getBalance(USER_ID2)).balance.toString()).toBe("1000");
    await expect(
      pool.query(
        `SELECT state FROM bursar.billing_auto_recharge_attempts
         WHERE subject_id = $1 AND provider_attempt_id = $2`,
        [USER_ID2, "auto_retry_submitted"],
      ),
    ).resolves.toMatchObject({ rows: [{ state: "succeeded" }] });
  });

  it("records a standalone invoice while rejecting a subscription-linked invoice before persistence", async () => {
    const { bm, bs } = await makePgComponents(pool);
    await expect(
      bs.upsertBillingInvoice({
        provider: PROVIDER,
        providerInvoiceId: "in_missing_subscription",
        providerSubscriptionId: "sub_missing_invoice",
        userId: USER_ID4,
        status: "open",
        amountDueMinor: 1000,
        amountPaidMinor: 0,
        currency: "USD",
        providerUpdatedAt: TEST_INSTANT,
      }),
    ).rejects.toMatchObject({ code: "STORE_ERROR", retryable: true });

    await bs.upsertBillingInvoice({
      provider: PROVIDER,
      providerInvoiceId: "in_standalone",
      userId: USER_ID4,
      status: "open",
      amountDueMinor: 1000,
      amountPaidMinor: 0,
      currency: "USD",
      metadata: { source: "manual_reconciliation" },
      providerUpdatedAt: TEST_INSTANT,
    });
    expect((await bm.listBillingInvoices(USER_ID4)).items).toMatchObject([
      expect.objectContaining({
        providerInvoiceId: "in_standalone",
        status: "open",
        amountDueMinor: 1000,
        amountPaidMinor: 0,
      }),
    ]);
  });

  it("pseudonymizes mutable financial identity data without deleting records", async () => {
    const { bm, bs } = await makePgComponents(pool);
    await bs.upsertBillingCustomer(PROVIDER, "cus_pseudonymize", USER_ID4, "pii@example.com");
    await bs.upsertBillingPayment({
      provider: PROVIDER,
      providerPaymentId: "py_pseudonymize",
      userId: USER_ID4,
      amountMinor: 1000,
      taxMinor: 0,
      currency: "USD",
      purpose: "subscription",
      status: "succeeded",
      providerUpdatedAt: TEST_INSTANT,
      metadata: { email: "pii@example.com" },
    });

    await expect(bm.pseudonymizeFinancialSubject(USER_ID4)).resolves.toBeUndefined();
    await bs.upsertBillingCustomer(
      PROVIDER,
      "cus_pseudonymize",
      USER_ID4,
      "reintroduced@example.com",
    );
    await bs.upsertBillingPayment({
      provider: PROVIDER,
      providerPaymentId: "py_pseudonymize",
      userId: USER_ID4,
      amountMinor: 1000,
      taxMinor: 0,
      currency: "USD",
      purpose: "subscription",
      status: "succeeded",
      metadata: { email: "reintroduced@example.com" },
      providerUpdatedAt: new Date(Date.now() + 1_000).toISOString(),
    });
    const state = await pool.query(
      `SELECT
         subject.pseudonymized_at IS NOT NULL AS pseudonymized,
         customer.email,
         customer.metadata AS customer_metadata,
         payment.metadata AS payment_metadata
       FROM bursar.subjects AS subject
       JOIN bursar.billing_customers AS customer ON customer.subject_id = subject.id
       JOIN bursar.billing_payments AS payment ON payment.subject_id = subject.id
       WHERE subject.id = $1`,
      [USER_ID4],
    );
    expect(state.rows[0]).toEqual({
      pseudonymized: true,
      email: null,
      customer_metadata: {},
      payment_metadata: {},
    });
  });

  // ── Dispute lifecycle ───────────────────────────────────────────────────

  it("claws back a lost top-up dispute and restores it when won", async () => {
    const { cm, bm } = await makePgComponents(pool);
    const base = { provider: PROVIDER, accountId: USER_ID, occurredAt: "2026-08-20T10:00:00Z" };
    await expect(
      bm.ingestBillingEvent({
        ...base,
        eventId: "dispute-payment",
        eventType: "payment.succeeded",
        payment: {
          providerPaymentId: "disputed-payment",
          amountMinor: 1000,
          taxMinor: 0,
          currency: "USD",
          purpose: "credit_topup",
          status: "succeeded",
          refs: { priceId: PRICE_ID_TOPUP },
        },
      }),
    ).resolves.toMatchObject({ handled: true });
    expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("1000");
    await expect(
      bm.ingestBillingEvent({
        ...base,
        occurredAt: "2026-08-20T10:01:00Z",
        eventId: "dispute-lost",
        eventType: "dispute.closed",
        dispute: {
          providerDisputeId: "dispute",
          providerPaymentId: "disputed-payment",
          status: "lost",
        },
      }),
    ).resolves.toEqual({ handled: true, action: "dispute_clawback" });
    expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("0");
    await expect(
      bm.ingestBillingEvent({
        ...base,
        occurredAt: "2026-08-20T10:02:00Z",
        eventId: "dispute-won",
        eventType: "dispute.closed",
        dispute: {
          providerDisputeId: "dispute",
          providerPaymentId: "disputed-payment",
          status: "won",
        },
      }),
    ).resolves.toEqual({ handled: true, action: "dispute_restored" });
    expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("1000");
  });

  it("dispute created and closed", async () => {
    const { bm, bs } = await makePgComponents(pool);
    await bs.upsertBillingPayment({
      provider: PROVIDER,
      providerPaymentId: "py_disp",
      userId: USER_ID,
      amountMinor: 1000,
      taxMinor: 0,
      currency: "USD",
      purpose: "subscription",
      status: "succeeded",
      providerUpdatedAt: TEST_INSTANT,
    });
    const created = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_disp_1",
      eventType: "dispute.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      customer: { providerCustomerId: "cus_disp" },
      dispute: {
        providerDisputeId: "dp_cycle",
        providerPaymentId: "py_disp",
        status: "needs_response",
        reason: "fraudulent",
      },
    });
    expect(created.action).toBe("dispute_recorded");
    const closed = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_disp_2",
      eventType: "dispute.closed",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      customer: { providerCustomerId: "cus_disp" },
      dispute: {
        providerDisputeId: "dp_cycle",
        providerPaymentId: "py_disp",
        status: "won",
        reason: "won",
      },
    });
    expect(closed.action).toBe("dispute_recorded");
  });

  it("fails closed when a dispute references an unknown payment", async () => {
    const { bm } = await makePgComponents(pool);
    await expect(
      bm.ingestBillingEvent({
        provider: PROVIDER,
        eventId: "evt_dispute_unknown_payment",
        eventType: "dispute.created",
        occurredAt: new Date().toISOString(),
        accountId: USER_ID,
        dispute: {
          providerDisputeId: "dp_unknown_payment",
          providerPaymentId: "py_unknown_payment",
          status: "needs_response",
          reason: "fraudulent",
        },
      }),
    ).resolves.toMatchObject({
      handled: false,
      error: "billing_event_processing_failed:STORE_ERROR",
    });
  });

  // ── Invoice.paid ────────────────────────────────────────────────────────

  it("invoice paid records invoice and renews subscription", async () => {
    const { cm, bm } = await makePgComponents(pool);
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_ip_1",
      eventType: "customer.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      customer: { providerCustomerId: "cus_ip" },
    });
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_ip_2",
      eventType: "subscription.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      customer: { providerCustomerId: "cus_ip" },
      subscription: {
        providerSubscriptionId: "sub_ip",
        status: "active",
        periodStart: "2025-06-01T00:00:00Z",
        periodEnd: "2025-07-01T00:00:00Z",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    const result = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_ip_3",
      eventType: "invoice.paid",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      customer: { providerCustomerId: "cus_ip" },
      subscription: {
        providerSubscriptionId: "sub_ip",
        status: "active",
        periodStart: "2025-07-01T00:00:00Z",
        periodEnd: "2025-08-01T00:00:00Z",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
      invoice: {
        providerInvoiceId: "in_ip",
        status: "paid",
        amountPaidMinor: 1000,
        amountDueMinor: 1000,
        currency: "USD",
        periodStart: "2025-07-01T00:00:00Z",
        periodEnd: "2025-08-01T00:00:00Z",
      },
    });
    expect(result.handled).toBe(true);
    const plan = await cm.getUserPlan(USER_ID);
    expect(plan.planId).not.toBeNull();
  });

  // ── Subscription trial_will_end ─────────────────────────────────────────

  it("subscription trial will end callback", async () => {
    let called = false;
    const pool2 = new pg.Pool({ connectionString: DATABASE_URL!, max: 1 });
    const cs2 = new PostgresStore({
      postgres: DATABASE_URL!,
      tenantId: TEST_TENANT_ID,
      providerEnvironment: "test",
    });
    try {
      const cm2 = new CreditsService(cs2);
      await cm2.catalog.publishAndActivate(PRICING_DICT);
      const bs2 = new PostgresBillingStore({
        postgres: pool2,
        tenantId: TEST_TENANT_ID,
        providerEnvironment: "test",
      });
      const bm2 = new BillingService(bs2, {
        provisioning: cm2,
        eventHandlers: {
          [BillingEventType.SUBSCRIPTION_TRIAL_WILL_END]: async (_event, _userId) => {
            called = true;
          },
        },
      });
      const result = await bm2.ingestBillingEvent({
        provider: PROVIDER,
        eventId: "evt_twe_1",
        eventType: "subscription.trial_will_end",
        occurredAt: new Date().toISOString(),
        accountId: USER_ID,
        subscription: { providerSubscriptionId: "sub_trial_will_end" },
      });
      expect(result.handled).toBe(true);
      expect(called).toBe(true);
    } finally {
      await cs2.close().catch(() => {});
      await pool2.end().catch(() => {});
    }
  });

  // ── Subscription updated ────────────────────────────────────────────────

  it("subscription updated upserts state", async () => {
    const { cm, bm, bs } = await makePgComponents(pool);
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_up_1",
      eventType: "subscription.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: "sub_up",
        status: "active",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_up_2",
      eventType: "subscription.updated",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: "sub_up",
        status: "active",
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    const sub = await bs.getBillingSubscription(PROVIDER, "sub_up");
    expect(sub!.status).toBe("active");

    const unmapped = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_up_unmapped_lookup",
      eventType: "subscription.updated",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: "sub_up",
        status: "active",
        refs: { lookupKey: "provider-plan-slug-not-yet-catalogued" },
      },
    });
    expect(unmapped).toEqual({ handled: true, action: "subscription_updated" });
    expect((await cm.getUserPlan(USER_ID)).planKey).toBe("pro");
  });

  // ── Subscription plan changed ───────────────────────────────────────────

  it("subscription plan changed", async () => {
    const { cm, bm, bs } = await makePgComponents(pool);
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_pc_1",
      eventType: "subscription.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: "sub_pc",
        status: "active",
        periodStart: TEST_INSTANT,
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    const originalPlan = await cm.getUserPlan(USER_ID);
    const target = await bs.resolveBillingOffer(PROVIDER, null, "price_yearly_10000");
    expect(target).not.toBeNull();
    await bm.createBillingSubscriptionChange({
      provider: PROVIDER,
      providerSubscriptionId: "sub_pc",
      toOfferId: target!.offerId,
      effectiveAt: "2030-01-01T00:00:00.000Z",
      effective: "immediate",
      idempotencyKey: "change:sub_pc:enterprise",
    });
    const result = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_pc_2",
      eventType: "subscription.plan_changed",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: "sub_pc",
        status: "active",
        refs: { priceId: "price_yearly_10000" },
      },
    });
    expect(result.action).toBe("subscription_plan_changed");
    const plan = await cm.getUserPlan(USER_ID);
    expect(plan.planKey).toBe("enterprise");
    expect(plan.planAssignedAt?.toISOString()).toBe(originalPlan.planAssignedAt?.toISOString());
    expect(await bm.getOpenBillingSubscriptionChange(PROVIDER, "sub_pc")).toBeNull();
    expect((await bm.getActiveSubscription(USER_ID))?.offerKey).toBe("enterprise_yearly");
  });

  it("does not advance a pending plan change from a stale provider event", async () => {
    const { cm, bm, bs } = await makePgComponents(pool);
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_pc_stale_created",
      eventType: BillingEventType.SUBSCRIPTION_CREATED,
      occurredAt: "2026-08-20T12:00:02.000Z",
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: "sub_pc_stale",
        status: "active",
        periodStart: TEST_INSTANT,
        refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
      },
    });
    const target = await bs.resolveBillingOffer(PROVIDER, null, "price_yearly_10000");
    expect(target).not.toBeNull();
    const pending = await bm.createBillingSubscriptionChange({
      provider: PROVIDER,
      providerSubscriptionId: "sub_pc_stale",
      toOfferId: target!.offerId,
      effectiveAt: "2030-01-01T00:00:00.000Z",
      effective: "immediate",
      idempotencyKey: "change:sub_pc_stale:enterprise",
    });

    const result = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_pc_stale_change",
      eventType: BillingEventType.SUBSCRIPTION_PLAN_CHANGED,
      occurredAt: "2026-08-20T12:00:01.000Z",
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: "sub_pc_stale",
        status: "active",
        refs: { priceId: "price_yearly_10000" },
      },
    });

    expect(result.action).toBe("stale_subscription_event");
    expect((await cm.getUserPlan(USER_ID)).planKey).toBe("pro");
    expect((await bm.getOpenBillingSubscriptionChange(PROVIDER, "sub_pc_stale"))?.id).toBe(
      pending.id,
    );
  });

  // ── Ignored event types ─────────────────────────────────────────────────

  it("checkout.expired is ignored", async () => {
    const { bm } = await makePgComponents(pool);
    const result = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_ign_1",
      eventType: "checkout.expired",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
    });
    expect(result.handled).toBe(true);
    expect(result.action).toBe("ignored");
  });

  // ── Payment edge cases ──────────────────────────────────────────────────

  it("payment succeeded without refs", async () => {
    const { bm } = await makePgComponents(pool);
    const result = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_pay_norefs",
      eventType: "payment.succeeded",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      payment: {
        providerPaymentId: "py_norefs",
        amountMinor: 500,
        taxMinor: 0,
        currency: "USD",
        purpose: "subscription",
        status: "succeeded",
      },
    });
    expect(result.handled).toBe(true);
    expect(result.action).toBe("payment_succeeded");
  });

  it("rejects a non-integral top-up quantity without granting credits", async () => {
    const { cm, bm } = await makePgComponents(pool);
    const result = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_pay_cap",
      eventType: "payment.succeeded",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      customer: { providerCustomerId: "cus_paycap" },
      payment: {
        providerPaymentId: "py_cap",
        amountMinor: 99999,
        taxMinor: 0,
        currency: "USD",
        refs: { productId: "prod_topup", priceId: PRICE_ID_TOPUP },
        purpose: "credit_topup",
        status: "succeeded",
      },
    });
    expect(result).toEqual({ handled: false, error: "invalid_topup_quantity" });
    expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("0");
  });

  it("rejects a top-up payment above the configured quantity ceiling", async () => {
    const { cm, bm } = await makePgComponents(pool);
    const result = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_pay_topup_over_max",
      eventType: "payment.succeeded",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      payment: {
        providerPaymentId: "py_topup_over_max",
        amountMinor: 101_000,
        taxMinor: 0,
        currency: "USD",
        refs: { productId: "prod_topup", priceId: PRICE_ID_TOPUP },
        purpose: "credit_topup",
        status: "succeeded",
      },
    });

    expect(result).toMatchObject({
      handled: false,
      error: "topup_amount_out_of_bounds",
    });
    expect((await cm.getBalance(USER_ID)).balance.toString()).toBe("0");
  });

  // ── Manager no-creditManager edge cases ─────────────────────────────────

  it("subscription created without credit manager", async () => {
    const pool3 = new pg.Pool({ connectionString: DATABASE_URL!, max: 1 });
    try {
      const bs3 = new PostgresBillingStore({
        postgres: pool3,
        tenantId: TEST_TENANT_ID,
        providerEnvironment: "test",
      });
      const bm3 = new BillingService(bs3);
      const cs3 = new PostgresStore({
        postgres: pool3,
        tenantId: TEST_TENANT_ID,
        providerEnvironment: "test",
      });
      const cm3 = new CreditsService(cs3);
      await cm3.catalog.publishAndActivate(PRICING_DICT);
      const result = await bm3.ingestBillingEvent({
        provider: PROVIDER,
        eventId: "evt_nocm_1",
        eventType: "subscription.created",
        occurredAt: new Date().toISOString(),
        accountId: "00000000-0000-0000-0000-000000000010",
        subscription: {
          providerSubscriptionId: "sub_nocm",
          status: "active",
          refs: { productId: PRODUCT_ID, priceId: PRICE_ID },
        },
      });
      expect(result.handled).toBe(true);
    } finally {
      await pool3.end().catch(() => {});
    }
  });

  it("rejects dispute created without dispute data", async () => {
    const { bm } = await makePgComponents(pool);
    await expect(
      bm.ingestBillingEvent({
        provider: PROVIDER,
        eventId: "evt_disp_noop",
        eventType: "dispute.created",
        occurredAt: new Date().toISOString(),
        accountId: USER_ID,
      }),
    ).rejects.toThrow("dispute.created requires dispute data");
  });

  // ── Resolve offer by lookup key ─────────────────────────────────────────

  it("noncanonical lookup keys are not accepted by the typed catalog", async () => {
    const { bs } = await makePgComponents(pool);
    const offer = await bs.resolveBillingOfferByLookup(PROVIDER, "pro_monthly_lookup");
    expect(offer).toBeNull();
  });
  it("resolve billing offer by lookup key not found", async () => {
    const { bs } = await makePgComponents(pool);
    expect(await bs.resolveBillingOfferByLookup(PROVIDER, "nonexistent")).toBeNull();
  });

  // ── User subscriptions ──────────────────────────────────────────────────

  it("get user subscriptions lists all", async () => {
    const { bs } = await makePgComponents(pool);
    const listUid = "00000000-0000-0000-0000-000000000011";
    await bs.upsertBillingSubscription({
      userId: listUid,
      provider: PROVIDER,
      providerSubscriptionId: "sub_list_1",
      offerKey: "pro_monthly",
      status: "active",
      providerUpdatedAt: "2025-01-01T00:00:00Z",
      cancelAtPeriodEnd: false,
    });
    await bs.upsertBillingSubscription({
      userId: listUid,
      provider: "dodo",
      providerSubscriptionId: "sub_list_2",
      offerKey: "pro_monthly",
      status: "active",
      providerUpdatedAt: "2025-01-01T00:00:00Z",
      cancelAtPeriodEnd: false,
    });
    const subs = await bs.getUserSubscriptions(listUid);
    expect(subs.length).toBeGreaterThanOrEqual(2);
  });

  it("get user subscription filters by status", async () => {
    const { bs } = await makePgComponents(pool);
    const statusUid = "00000000-0000-0000-0000-000000000012";
    await bs.upsertBillingSubscription({
      userId: statusUid,
      provider: PROVIDER,
      providerSubscriptionId: "sub_status_1",
      offerKey: "pro_monthly",
      status: "canceled",
      providerUpdatedAt: "2025-01-01T00:00:00Z",
      cancelAtPeriodEnd: false,
    });
    const activeSub = await bs.getUserSubscription(statusUid, ["active"]);
    expect(activeSub).toBeNull();
    const canceledSub = await bs.getUserSubscription(statusUid, ["canceled"]);
    expect(canceledSub).not.toBeNull();
    expect(canceledSub!.status).toBe("canceled");
  });

  it("prefers a current subscription after an older provider reports cancellation", async () => {
    const { bs, bm } = await makePgComponents(pool);
    await bs.upsertBillingSubscription({
      userId: USER_ID,
      provider: "stripe",
      providerSubscriptionId: "sub_old_provider",
      offerKey: "pro_monthly",
      status: "active",
      providerUpdatedAt: "2026-01-01T00:00:00Z",
      cancelAtPeriodEnd: false,
    });
    await bs.upsertBillingSubscription({
      userId: USER_ID,
      provider: "dodo",
      providerSubscriptionId: "sub_new_provider",
      offerKey: "pro_monthly",
      status: "active",
      providerUpdatedAt: "2026-01-02T00:00:00Z",
      cancelAtPeriodEnd: false,
    });
    await bm.ingestBillingEvent({
      provider: "stripe",
      eventId: "evt_old_provider_canceled_late",
      eventType: "subscription.canceled",
      occurredAt: "2026-01-03T00:00:00Z",
      accountId: USER_ID,
      subscription: { providerSubscriptionId: "sub_old_provider", status: "canceled" },
    });
    expect(await bm.getUserSubscription(USER_ID)).toMatchObject({
      provider: "dodo",
      providerSubscriptionId: "sub_new_provider",
      status: "active",
    });
  });

  // ── Customer updated event ──────────────────────────────────────────────

  it("customer updated upserts customer", async () => {
    const { bm, bs } = await makePgComponents(pool);
    const result = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_cus_upd_1",
      eventType: "customer.updated",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      customer: { providerCustomerId: "cus_upd", email: "updated@test.com" },
    });
    expect(result.handled).toBe(true);
    const uid = await bs.getBillingCustomer(PROVIDER, "cus_upd");
    expect(uid).toBe(USER_ID);
  });

  it("resolves webhook identity from durable references and preserves subscription status transitions", async () => {
    const { bm, bs } = await makePgComponents(pool);
    await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_identity_customer",
      eventType: "customer.created",
      occurredAt: new Date().toISOString(),
      accountId: USER_ID,
      customer: { providerCustomerId: "cus_identity" },
    });

    const created = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_identity_subscription",
      eventType: "subscription.created",
      occurredAt: new Date().toISOString(),
      customer: { providerCustomerId: "cus_identity" },
      subscription: {
        providerSubscriptionId: "sub_identity",
        status: "active",
        refs: { priceId: PRICE_ID },
      },
    });
    expect(created).toMatchObject({
      handled: true,
      action: "subscription_created",
    });

    const paused = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_identity_paused",
      eventType: "subscription.paused",
      occurredAt: new Date().toISOString(),
      subscription: { providerSubscriptionId: "sub_identity" },
    });
    expect(paused).toMatchObject({
      handled: true,
      action: "subscription_paused",
    });
    expect((await bs.getBillingSubscription(PROVIDER, "sub_identity"))?.status).toBe("paused");

    const resumed = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_identity_resumed",
      eventType: "subscription.resumed",
      occurredAt: new Date().toISOString(),
      subscription: {
        providerSubscriptionId: "sub_identity",
        refs: { priceId: PRICE_ID },
      },
    });
    expect(resumed).toMatchObject({
      handled: true,
      action: "subscription_resumed",
    });
    expect((await bs.getBillingSubscription(PROVIDER, "sub_identity"))?.status).toBe("active");

    await bs.upsertBillingPayment({
      provider: PROVIDER,
      providerPaymentId: "py_identity",
      userId: USER_ID,
      amountMinor: 1000,
      taxMinor: 0,
      currency: "USD",
      purpose: "subscription",
      status: "failed",
      providerUpdatedAt: TEST_INSTANT,
    });
    const failed = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_identity_payment_failed",
      eventType: "payment.failed",
      occurredAt: new Date().toISOString(),
      payment: {
        providerPaymentId: "py_identity",
        amountMinor: 1000,
        taxMinor: 0,
        currency: "USD",
        purpose: "subscription",
        status: "failed",
      },
    });
    expect(failed).toMatchObject({
      handled: true,
      action: "payment_failed_recorded",
    });
  });

  it("rejects subscription events without a resolvable account", async () => {
    const { bm } = await makePgComponents(pool);
    const eventTypes = [
      "subscription.created",
      "subscription.updated",
      "subscription.canceled",
    ] as const;

    for (const [index, eventType] of eventTypes.entries()) {
      const withoutAccount = await bm.ingestBillingEvent({
        provider: PROVIDER,
        eventId: `evt_missing_account_${index}`,
        eventType,
        occurredAt: new Date().toISOString(),
        subscription: { providerSubscriptionId: "sub-missing-account" },
      });
      expect(withoutAccount).toMatchObject({
        handled: false,
        error: "account_not_found",
      });
    }
  });

  it("converts a concurrent subscription creation race into a durable conflict", async () => {
    const { cm, bs: firstStore, bm: firstManager } = await makePgComponents(pool);
    const originalFirstUpsert = firstStore.upsertBillingSubscription.bind(firstStore);
    const secondManager = new BillingService(firstStore, { provisioning: cm });
    let arrivals = 0;
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const pauseBeforeUpsert = async (state: BillingSubscriptionState): Promise<void> => {
      arrivals += 1;
      if (arrivals === 2) release();
      await gate;
      if (state.providerSubscriptionId === "sub_race_1") {
        await originalFirstUpsert(state);
        return;
      }
      for (let attempt = 0; attempt < 20; attempt += 1) {
        const persisted = await pool.query(
          `SELECT 1
           FROM bursar.billing_subscriptions
           WHERE provider = $1 AND provider_subscription_id = $2
           LIMIT 1`,
          [PROVIDER, "sub_race_1"],
        );
        if (persisted.rowCount) break;
        await new Promise((resolve) => setTimeout(resolve, 5));
      }
      await originalFirstUpsert(state);
    };
    vi.spyOn(firstStore, "upsertBillingSubscription").mockImplementation((state) =>
      pauseBeforeUpsert(state),
    );

    try {
      const [first, second] = await Promise.all([
        firstManager.ingestBillingEvent({
          provider: PROVIDER,
          eventId: "evt_race_subscription_1",
          eventType: "subscription.created",
          occurredAt: new Date().toISOString(),
          accountId: USER_ID,
          subscription: {
            providerSubscriptionId: "sub_race_1",
            status: "active",
            refs: { priceId: PRICE_ID },
          },
        }),
        secondManager.ingestBillingEvent({
          provider: PROVIDER,
          eventId: "evt_race_subscription_2",
          eventType: "subscription.created",
          occurredAt: new Date().toISOString(),
          accountId: USER_ID,
          subscription: {
            providerSubscriptionId: "sub_race_2",
            status: "active",
            refs: { priceId: PRICE_ID },
          },
        }),
      ]);
      expect([first.handled, second.handled].sort()).toEqual([false, true]);
      expect([first.error, second.error].filter(Boolean)).toEqual(["subscription_conflict"]);
      const subscriptions = await firstStore.getUserSubscriptions(USER_ID);
      expect(subscriptions.filter((subscription) => subscription.status === "active")).toHaveLength(
        1,
      );
      const conflicts = await pool.query(
        `SELECT duplicate_provider_subscription_id
         FROM bursar.billing_subscription_conflicts`,
      );
      expect(conflicts.rows).toHaveLength(1);
    } finally {
      release();
    }
  });

  it("re-evaluates access across provider subscription state transitions", async () => {
    const { cm, bm, bs } = await makePgComponents(pool);
    const subscriptionId = "sub_access_transitions";
    const created = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_access_created",
      eventType: "subscription.created",
      occurredAt: "2026-08-19T13:00:00.000Z",
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: subscriptionId,
        status: "active",
        refs: { priceId: PRICE_ID },
      },
    });
    expect(created).toMatchObject({
      handled: true,
      action: "subscription_created",
    });
    expect((await cm.getUserPlan(USER_ID)).planKey).toBe("pro");

    const refreshed = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_access_updated_without_refs",
      eventType: "subscription.updated",
      occurredAt: "2026-08-19T13:00:01.000Z",
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: subscriptionId,
        status: "active",
      },
    });
    expect(refreshed).toMatchObject({
      handled: true,
      action: "subscription_updated",
    });
    expect((await cm.getUserPlan(USER_ID)).planKey).toBe("pro");

    const grace = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_access_past_due",
      eventType: "subscription.updated",
      occurredAt: "2026-08-19T13:00:02.000Z",
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: subscriptionId,
        status: "past_due",
        refs: { priceId: PRICE_ID },
      },
    });
    expect(grace).toMatchObject({
      handled: true,
      action: "subscription_updated",
    });
    expect((await cm.getUserPlan(USER_ID)).planKey).toBe("pro");

    const unmappedGrace = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_access_past_due_unmapped",
      eventType: "subscription.updated",
      occurredAt: "2026-08-19T13:00:03.000Z",
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: subscriptionId,
        status: "past_due",
        refs: { lookupKey: "provider-plan-slug-not-yet-catalogued" },
      },
    });
    expect(unmappedGrace).toMatchObject({
      handled: true,
      action: "subscription_updated",
    });
    expect((await cm.getUserPlan(USER_ID)).planKey).toBe("pro");

    const storedGrace = await bs.getBillingSubscription(PROVIDER, subscriptionId);
    if (!storedGrace) throw new Error("expected persisted past-due subscription");
    await bm.getUserSubscription(USER_ID);
    expect((await cm.getUserPlan(USER_ID)).planKey).toBe("free");
    const expiredGrace = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_access_past_due_expired",
      eventType: "subscription.updated",
      occurredAt: "2026-08-19T13:00:05.000Z",
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: subscriptionId,
        status: "past_due",
      },
    });
    expect(expiredGrace).toMatchObject({
      handled: true,
      action: "subscription_updated",
    });
    expect((await cm.getUserPlan(USER_ID)).planKey).toBe("free");

    const canceled = await bm.ingestBillingEvent({
      provider: PROVIDER,
      eventId: "evt_access_canceled",
      eventType: "subscription.updated",
      occurredAt: "2026-08-19T13:00:06.000Z",
      accountId: USER_ID,
      subscription: {
        providerSubscriptionId: subscriptionId,
        status: "canceled",
      },
    });
    expect(canceled).toMatchObject({
      handled: true,
      action: "subscription_updated",
    });
    expect((await cm.getUserPlan(USER_ID)).planKey).toBe("free");
    await expect(bs.getBillingSubscription(PROVIDER, subscriptionId)).resolves.toMatchObject({
      status: "canceled",
    });
  });
});

describe.runIf(DATABASE_URL)("top-up grant purchase identity", () => {
  it("does not grant the same payment again after catalog activation", async () => {
    const pool = new pg.Pool({ connectionString: DATABASE_URL!, max: 1 });
    try {
      await applyMigrations(pool);
      await truncateBursarTables(pool);
      const { cm, bm } = await makePgComponents(pool);
      const event = {
        provider: PROVIDER,
        eventId: "review-1",
        eventType: "payment.succeeded",
        occurredAt: new Date().toISOString(),
        accountId: USER_ID2,
        payment: {
          providerPaymentId: "review-payment",
          amountMinor: 1000,
          taxMinor: 0,
          currency: "USD",
          refs: { priceId: PRICE_ID_TOPUP },
          purpose: "credit_topup",
          status: "succeeded",
        },
      } satisfies BillingEvent;
      const one = await bm.ingestBillingEvent(event);
      const control = await bm.ingestBillingEvent({
        ...event,
        eventId: "review-2",
      });
      const before = await cm.getBalance(USER_ID2);
      const next = structuredClone(PRICING_DICT);
      next.commerce.offers.standard_topup.display_name = "Revised topup";
      next.commerce.offers.standard_topup.credits_per_unit = "2000";
      await cm.catalog.publishAndActivate(next);
      const afterEvent = await bm.ingestBillingEvent({
        ...event,
        eventId: "review-3",
      });
      const after = await cm.getBalance(USER_ID2);
      const grants = await pool.query("SELECT count(*) AS n FROM bursar.billing_credit_grants");
      expect(one.handled).toBe(true);
      expect(control.handled).toBe(true);
      expect(afterEvent.handled).toBe(true);
      expect(before.balance.toString()).toBe("1000");
      expect(after.balance.toString()).toBe("1000");
      expect(grants.rows[0]?.n).toBe("1");
    } finally {
      await pool.end();
    }
  }, 120000);
});

describe.runIf(DATABASE_URL)("provider-only payment recovery", () => {
  it.each([false, true])(
    "retains original terms after grant failure and catalog activation (new provider event: %s)",
    async (newEventId) => {
      const pool = new pg.Pool({ connectionString: DATABASE_URL!, max: 1 });
      try {
        await applyMigrations(pool);
        await truncateBursarTables(pool);
        const { cm, bm, bs } = await makePgComponents(pool);
        const fail = vi
          .spyOn(PostgresBillingStore.prototype, "grantBillingCredit")
          .mockRejectedValueOnce(new Error("temporary failure"));
        const event = {
          provider: PROVIDER,
          eventId: "recover-purchase",
          eventType: "payment.succeeded",
          occurredAt: new Date().toISOString(),
          accountId: USER_ID2,
          payment: {
            providerPaymentId: "recover-payment",
            amountMinor: 1000,
            taxMinor: 0,
            currency: "USD",
            refs: { priceId: PRICE_ID_TOPUP },
            purpose: "credit_topup",
            status: "succeeded",
          },
        } satisfies BillingEvent;
        try {
          expect((await bm.ingestBillingEvent(event)).handled).toBe(false);
        } finally {
          fail.mockRestore();
        }
        expect(await bs.getBillingPayment(PROVIDER, "recover-payment")).toBeNull();
        const next = structuredClone(PRICING_DICT);
        next.commerce.offers.standard_topup.credits_per_unit = "2000";
        await cm.catalog.publishAndActivate(next);
        const retryEvent = newEventId
          ? { ...event, eventId: "recover-purchase-redelivery" }
          : event;
        expect((await bm.ingestBillingEvent(retryEvent)).handled).toBe(true);
        expect((await cm.getBalance(USER_ID2)).balance.toString()).toBe("1000");
        const rows = await pool.query("SELECT count(*) AS n FROM bursar.billing_credit_grants");
        expect(rows.rows[0]?.n).toBe("1");
      } finally {
        await pool.end();
      }
    },
    120000,
  );
});

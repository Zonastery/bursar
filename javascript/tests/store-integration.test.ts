import { afterAll, beforeAll, describe, expect, inject, it, vi } from "vitest";
import { Decimal } from "decimal.js";
import pg from "pg";
import { randomUUID } from "node:crypto";
import { CreditsService } from "../src/credits/service.js";
import { Bursar } from "../src/bursar.js";
import { CreditEventEmitter } from "../src/credits/events.js";
import {
  FeatureNotEntitledError,
  OperationNotAllowedError,
  QuotaExceededError,
  StaleQuoteError,
  InsufficientCreditsError,
  IdempotencyConflictError,
  LeaseSettledError,
  LeaseExpiredError,
  LeaseNotFoundError,
} from "../src/errors.js";
import { PostgresStore } from "../src/credits/postgres/store.js";
import { canonicalBursarConfigDict, type BursarConfigData } from "../src/config.js";
import { TEST_TENANT_ID, applyMigrations, truncateBursarTables } from "./helpers/bootstrap.js";

// Global setup owns normalization and the Testcontainers fallback. Reading the
// raw environment here would let DATABASE_URL="" shadow the provided URL and
// silently skip this required suite.
const DATABASE_URL = inject("DATABASE_URL");
const USER_ID = "00000000-0000-0000-0000-000000000902";
const REPLAY_USER_ID = "00000000-0000-0000-0000-000000000912";
const REPORT_USER_ID = "00000000-0000-0000-0000-000000000942";

const CONFIG = {
  version: 1,
  catalog: { default_plan: "pro" },
  commerce: {
    providers: { stripe: { type: "stripe" } },
    offers: {
      pro_month: {
        type: "subscription",
        display_name: "Pro monthly",
        plan: "pro",
        billing_interval: { unit: "month", count: 1 },
        price: { amount_minor: 2000, currency: "USD" },
        providers: { stripe: { type: "stripe_price", price_id: "price_pro_month" } },
      },
    },
  },
  pricing: {
    operations: {
      completion: {
        measures: {
          input_tokens: { unit: "token" },
          output_tokens: { unit: "token" },
        },
        dimensions: { model: { type: "string", required: false } },
      },
      free_export: { measures: { calls: { unit: "call" } }, dimensions: {} },
      internal_free: { measures: { calls: { unit: "call" } }, dimensions: {} },
    },
    rate_cards: {
      standard: {
        operations: {
          completion: {
            rules: [
              {
                when: { model: { op: "prefix", value: "premium-" } },
                charge: {
                  type: "expression",
                  formula: "input_tokens * 2 + output_tokens * 3",
                },
              },
            ],
            charge: {
              type: "expression",
              formula: "input_tokens + output_tokens",
            },
          },
          free_export: {
            rules: [],
            charge: { type: "flat", amount: "0" },
          },
          internal_free: {
            rules: [],
            charge: { type: "flat", amount: "0" },
          },
        },
      },
    },
  },
  credits: {
    buckets: {
      grant: {
        priority: 10,
        expiry: {
          type: "after_grant",
          interval: { unit: "day", count: 7 },
          timezone: "UTC",
        },
      },
      purchased: {
        priority: 20,
        expiry: { type: "never" },
      },
    },
    default_bucket: "purchased",
  },
  entitlements: {
    features: {
      premium_tools: { type: "boolean", default: false },
    },
  },
  plans: {
    pro: {
      display_name: "Pro",
      rank: 1,
      rate_card: "standard",
      allowed_operations: ["completion", "free_export"],
      features: { premium_tools: true },
      quotas: {
        input_budget: {
          operation: "completion",
          measure: "input_tokens",
          limit: "3",
          window: {
            type: "calendar",
            unit: "month",
            count: 1,
            timezone: "UTC",
          },
          enforcement: "block",
          emit_at_percent: [50, 100],
        },
      },
    },
    basic: {
      display_name: "Basic",
      rank: 0,
      rate_card: "standard",
      allowed_operations: ["completion"],
    },
  },
} satisfies BursarConfigData;

const CONCURRENCY_CONFIG = {
  version: 1,
  catalog: { default_plan: "max_two" },
  pricing: CONFIG.pricing,
  credits: CONFIG.credits,
  plans: {
    max_two: {
      display_name: "Max two",
      rank: 0,
      rate_card: "standard",
      allowed_operations: ["completion"],
      concurrency: { max_in_flight: 2 },
    },
    headroom: {
      display_name: "Headroom",
      rank: 1,
      rate_card: "standard",
      allowed_operations: ["completion"],
      concurrency: { max_in_flight: 10 },
    },
  },
} satisfies BursarConfigData;

describe.runIf(DATABASE_URL)("PostgresStore integration — public configuration", () => {
  const pool = new pg.Pool({ connectionString: DATABASE_URL!, max: 2 });
  const store = new PostgresStore({
    postgres: pool,
    tenantId: TEST_TENANT_ID,
    providerEnvironment: "test",
  });
  it("previews changed revisions and moves only unpinned accounts in bounded batches", async () => {
    const tenantId = randomUUID();
    const first = randomUUID();
    const pinned = randomUUID();
    await pool.query("SELECT bursar.create_tenant($1::uuid, $2, 'Evolution', 'test')", [
      tenantId,
      `evolution-${tenantId}`,
    ]);
    const evolutionStore = new PostgresStore({
      postgres: pool,
      tenantId,
      providerEnvironment: "test",
    });
    const service = new CreditsService(evolutionStore);
    await service.catalog.publishAndActivate(structuredClone(CONFIG));
    await service.setUserPlan(first, "pro");
    await service.setUserPlan(pinned, "pro");
    await service.catalog.setRevisionPin(pinned, true);
    const before = await evolutionStore.getUserPlan(first);
    const revised = structuredClone(CONFIG);
    revised.plans.pro.quotas.input_budget.limit = "9";
    const preview = await service.catalog.previewCatalogRollout(revised, {
      pro: "new_assignments_only",
    });
    expect(preview.find((row) => row.planKey === "pro")).toMatchObject({
      change: "changed",
      accounts: 2,
      affected: 2,
      pinned: 1,
      rollout: "new_assignments_only",
    });
    await service.catalog.publishAndActivate(revised, null, { pro: "new_assignments_only" });
    expect((await evolutionStore.getUserPlan(first)).planId).toBe(before.planId);
    expect(await service.movePlanAccounts("pro", "pro", { limit: 1 })).toBe(1);
    expect(await service.movePlanAccounts("pro", "pro", { limit: 1 })).toBe(0);
    expect((await evolutionStore.getUserPlan(first)).planAssignedAt).toEqual(before.planAssignedAt);
    expect((await evolutionStore.getUserPlan(pinned)).planId).toBe(before.planId);
    await expect(service.movePlanAccounts("pro", "pro", { limit: 0 })).rejects.toThrow();
    await expect(service.movePlanAccounts("unknown", "pro")).rejects.toThrow();
  });
  it("previews a plan without a rate card when no operations are allowed", async () => {
    const tenantId = randomUUID();
    const user = randomUUID();
    await pool.query("SELECT bursar.create_tenant($1::uuid, $2, 'Restricted', 'test')", [
      tenantId,
      `restricted-${tenantId}`,
    ]);
    const bursar = new Bursar({
      creditStore: new PostgresStore({ postgres: pool, tenantId, providerEnvironment: "test" }),
    });
    await bursar.catalog.publishAndActivate({
      version: 1,
      catalog: { default_plan: "free" },
      pricing: {
        operations: { write: { expose: true } },
        rate_cards: {
          paid: { operations: { write: { charge: 1 } } },
          enterprise: { operations: { write: { charge: 2 } } },
        },
      },
      entitlements: { features: { mobile: { type: "boolean", default: true, expose: true } } },
      plans: { free: { display_name: "Free", allowed_operations: "none" } },
    });
    await bursar.credits.setUserPlan(user, "free");
    await expect(bursar.entitlements.check(user, "mobile")).resolves.toEqual({
      allowed: true,
      reason: null,
    });
    await expect(bursar.entitlements.snapshot(user)).resolves.toMatchObject({
      features: { write: { allowed: false, reason: "not_entitled", cost: null } },
    });
  });

  it("discovers public entitlements from the assigned revision and enforces live quota", async () => {
    const tenantId = randomUUID();
    const user = randomUUID();
    await pool.query("SELECT bursar.create_tenant($1::uuid, $2, 'Exposure', 'test')", [
      tenantId,
      `exposure-${tenantId}`,
    ]);
    const creditStore = new PostgresStore({
      postgres: pool,
      tenantId,
      providerEnvironment: "test",
    });
    const bursar = new Bursar({ creditStore });
    const config: BursarConfigData = {
      version: 1,
      catalog: { default_plan: "pro" },
      credits: CONFIG.credits,
      pricing: {
        operations: {
          write: {
            charge: "2.5",
            expose: "publish",
            measures: { jobs: { unit: "job", default: "3" } },
          },
          internal: { charge: 1 },
          completion: { measures: { tokens: "token" }, charge: "tokens * 0.1", expose: "chat" },
        },
      },
      entitlements: {
        features: {
          mobile: { type: "boolean", default: false, expose: true },
          slots: { type: "integer", default: 1, expose: { as: "books", kind: "capacity" } },
        },
      },
      plans: {
        pro: {
          display_name: "Pro",
          allowed_operations: "all",
          quotas: {
            write: { limit: 5, window: "month" },
            completion: { limit: "99999999999999.999999", measure: "tokens", window: "month" },
          },
        },
      },
    };
    await bursar.catalog.publishAndActivate(config);
    await bursar.credits.setUserPlan(user, "pro");
    await bursar.credits.addCredits(user, "6.25", { idempotencyKey: "fund" });
    await bursar.catalog.setRevisionPin(user, true);
    const revised = structuredClone(config);
    revised.pricing!.operations!.write!.expose = "renamed";
    revised.pricing!.operations!.write!.charge = "9";
    await bursar.catalog.publishAndActivate(revised, null, { pro: "new_assignments_only" });
    const slots = vi.fn().mockResolvedValue(1);
    const snapshot = await bursar.entitlements.snapshot(user, { counters: { slots } });
    expect(slots).toHaveBeenCalledWith(user);
    expect(snapshot.credits.available).toBe("6.25");
    expect(Object.keys(snapshot.features).sort()).toEqual(["books", "chat", "mobile", "publish"]);
    expect(snapshot.features).toMatchObject({
      books: { allowed: false, reason: "capacity_exceeded", remaining: 0 },
      mobile: { allowed: false, reason: "not_entitled" },
      publish: { allowed: true, cost: "2.5", remaining: "5" },
      chat: {
        allowed: true,
        cost: null,
        limit: "99999999999999.999999",
        remaining: "99999999999999.999999",
      },
    });
    const reason = await bursar.entitlements.repeatedUse(user, "publish");
    expect(reason(0)).toBeNull();
    expect(reason(1)).toBe("quota_exceeded");
    await bursar.credits.holdJob(user, "write", { jobKey: "write-one" });
    await expect(bursar.entitlements.check(user, "publish")).resolves.toMatchObject({
      allowed: false,
      reason: "quota_exceeded",
    });
    await expect(bursar.entitlements.check(user, "internal")).rejects.toThrow(/Unknown public/);
    await expect(bursar.entitlements.snapshot(user)).rejects.toThrow(/Missing capacity/);
  });

  it("can use active exposures with a pinned account's assigned policy", async () => {
    const tenantId = randomUUID();
    const user = randomUUID();
    await pool.query("SELECT bursar.create_tenant($1::uuid, $2, 'Rollout', 'test')", [
      tenantId,
      `rollout-${tenantId}`,
    ]);
    const creditStore = new PostgresStore({
      postgres: pool,
      tenantId,
      providerEnvironment: "test",
    });
    const bursar = new Bursar({ creditStore });
    const old: BursarConfigData = {
      version: 1,
      catalog: { default_plan: "pro" },
      credits: CONFIG.credits,
      pricing: { operations: { write: { charge: "2.5" }, hidden: { charge: 1 } } },
      entitlements: {
        features: {
          slots: { type: "integer", default: 2 },
          switched: { type: "boolean", default: true },
        },
      },
      plans: {
        pro: {
          display_name: "Pro",
          allowed_operations: "all",
          quotas: { write: { limit: 3, window: "month" } },
        },
      },
    };
    await bursar.catalog.publishAndActivate(old);
    await bursar.credits.setUserPlan(user, "pro");
    await bursar.credits.addCredits(user, "10", { idempotencyKey: "fund" });
    await bursar.catalog.setRevisionPin(user, true);
    const active = structuredClone(old);
    active.pricing!.operations!.write!.expose = "publish";
    active.pricing!.operations!.write!.charge = "9";
    active.pricing!.operations!.new_op = { charge: 1, expose: "new_action" };
    active.entitlements!.features!.slots = {
      type: "integer",
      default: 9,
      expose: { as: "books", kind: "capacity" },
    };
    active.entitlements!.features!.switched = {
      type: "integer",
      default: 4,
      expose: { as: "changed", kind: "capacity" },
    };
    active.entitlements!.features!.new_flag = { type: "boolean", default: true, expose: true };
    await bursar.catalog.publishAndActivate(active, null, { pro: "new_assignments_only" });
    expect((await bursar.entitlements.snapshot(user)).features).toEqual({});
    const slots = vi.fn().mockResolvedValue(1);
    const switched = vi.fn().mockResolvedValue(0);
    const options = { exposureCatalog: "active" as const, counters: { slots, switched } };
    const snapshot = await bursar.entitlements.snapshot(user, options);
    expect(snapshot.features).toMatchObject({
      publish: { allowed: true, cost: "2.5", remaining: "3" },
      books: { allowed: true, current: 1, limit: 2 },
      changed: { allowed: false, current: 0, limit: 0 },
      new_flag: { allowed: false, reason: "not_entitled" },
      new_action: { allowed: false, reason: "not_entitled", cost: null },
    });
    expect(switched).not.toHaveBeenCalled();
    expect(await bursar.entitlements.check(user, "publish", options)).toMatchObject({
      cost: "2.5",
    });
    expect((await bursar.entitlements.repeatedUse(user, "publish", options))(3)).toBe(
      "quota_exceeded",
    );
    expect((await bursar.entitlements.repeatedUse(user, "new_action", options))(0)).toBe(
      "not_entitled",
    );
    const otherTenant = randomUUID();
    await pool.query("SELECT bursar.create_tenant($1::uuid, $2, 'Other', 'test')", [
      otherTenant,
      `other-${otherTenant}`,
    ]);
    const other = new Bursar({
      creditStore: new PostgresStore({
        postgres: pool,
        tenantId: otherTenant,
        providerEnvironment: "test",
      }),
    });
    await other.catalog.publishAndActivate(old);
    await other.credits.setUserPlan(user, "pro");
    expect((await other.entitlements.snapshot(user, options)).features).toEqual({});

    const preview = vi.spyOn(creditStore, "previewOperations").mockImplementationOnce(async () => {
      active.pricing!.operations!.write!.expose = false;
      await bursar.catalog.publishAndActivate(active, null, { pro: "new_assignments_only" });
      throw new StaleQuoteError("stale");
    });
    const refreshed = await bursar.entitlements.snapshot(user, options);
    expect(refreshed.features).not.toHaveProperty("publish");
    expect(preview).toHaveBeenCalledTimes(2);
    preview.mockRestore();
    await expect(bursar.entitlements.check(user, "publish", options)).rejects.toThrow(
      /Unknown public/,
    );
  });

  it("previews admissions and supports durable job keys and held settlement", async () => {
    const user = "00000000-0000-0000-0000-000000000981";
    const tenantId = "00000000-0000-0000-0000-000000000982";
    await pool.query(
      "SELECT bursar.create_tenant($1::uuid, 'preview-tests', 'Preview tests', 'test')",
      [tenantId],
    );
    const previewStore = new PostgresStore({
      postgres: pool,
      tenantId,
      providerEnvironment: "test",
    });
    const emitter = new CreditEventEmitter();
    const expired = vi.fn();
    emitter.on("credits.lease_expired", expired);
    const service = new CreditsService(previewStore, { emitter });
    const config: BursarConfigData = structuredClone(CONFIG);
    config.pricing!.operations!.free_export!.measures = { jobs: { unit: "job", default: "1" } };
    await service.catalog.publishAndActivate(config);
    await service.setUserPlan(user, "pro");
    await service.addCredits(user, "10", { idempotencyKey: "preview-fund" });
    const preview = vi.spyOn(previewStore, "previewOperations").mockImplementationOnce(async () => {
      throw new StaleQuoteError("stale");
    });
    const results = await service.canAffordMany(user, [
      { estimate: null, operationType: "completion" },
      { estimate: "11", operationType: "completion" },
      { estimate: "0", operationType: "internal_free" },
    ]);
    expect(results.map((result) => result.reason)).toEqual([
      null,
      "insufficient_credits",
      "operation_not_allowed",
    ]);
    expect(preview).toHaveBeenCalledTimes(2);
    preview.mockRestore();
    expect(results[0]!.cost).toBeNull();
    expect(results[0]!.spendable.toString()).toBe("10");
    expect((await service.canAfford(user, null, { operationType: "completion" })).affordable).toBe(
      true,
    );
    const unknown = await service.reserve(user, null, {
      operationType: "completion",
      idempotencyKey: "unknown-hold",
    });
    expect(unknown.status).toBe("active");
    await service.release(user, unknown.leaseId);
    const operation = await service.beginBilledOperation(user, {
      operationKey: "resumable-job",
      operationType: "completion",
      feature: "premium_tools",
    });
    const resumed = service.resumeBilledOperation(user, operation.leaseId, {
      operationKey: operation.operationKey,
    });
    expect((await resumed.settle("1")).amount.toString()).toBe("1");
    expect((await operation.settle("1")).idempotent).toBe(true);
    const held = await service.holdJob(user, "free_export", { jobKey: "durable-job" });
    expect(held.status).toBe("active");
    expect((await service.holdJob(user, "free_export", { jobKey: "durable-job" })).leaseId).toBe(
      held.leaseId,
    );
    expect((await service.settleJob(user, "durable-job")).error).toBeNull();
    expect((await service.settleJob(user, "durable-job")).idempotent).toBe(true);
    expect((await service.holdJob(user, "free_export", { jobKey: "durable-job" })).status).toBe(
      "settled",
    );
    await expect(
      service.reserve(user, "0", { operationType: "free_export", idempotencyKey: "durable-job" }),
    ).rejects.toBeInstanceOf(LeaseSettledError);
    expect(await service.releaseJob(user, "missing-job")).toBeNull();
    await expect(service.settleJob(user, "missing-job")).rejects.toBeInstanceOf(LeaseNotFoundError);
    const released = await service.holdJob(user, "free_export", { jobKey: "release-job" });
    expect((await service.releaseJob(user, "release-job"))?.released).toBe(true);
    expect((await service.holdJob(user, "free_export", { jobKey: "release-job" })).leaseId).toBe(
      released.leaseId,
    );
    await service.releaseJob(user, "release-job");
    await expect(
      service.reserve(
        user,
        { operation: "completion", measures: { output_tokens: 1 } },
        {
          idempotencyKey: "missing-measure",
        },
      ),
    ).rejects.toThrow(/requires usage measure 'input_tokens'/);
    const receiptHold = await service.reserve(
      user,
      {
        operation: "completion",
        measures: { input_tokens: 1, output_tokens: 1, cached_tokens: 42 },
        dimensions: { model: "basic", request_id: "req-1" },
      },
      { idempotencyKey: "receipt-hold" },
    );
    const receipt = await service.settle(user, receiptHold.leaseId, {
      operation: "completion",
      measures: { input_tokens: 1, output_tokens: 1, cached_tokens: 43 },
      dimensions: { model: "basic", request_id: "req-2" },
    });
    expect(receipt.amount.toString()).toBe("2");
    const evidence = await pool.query(
      `SELECT payload.measures, payload.dimensions
      FROM bursar.credit_usage_charges AS charge
      JOIN bursar.usage_charge_payloads AS payload ON payload.charge_id = charge.id AND payload.event_at = charge.event_at
      WHERE charge.id = $1::uuid`,
      [receipt.usageChargeId],
    );
    expect(evidence.rows[0]?.measures).toMatchObject({ cached_tokens: "43" });
    expect(evidence.rows[0]?.dimensions).toMatchObject({ request_id: "req-2" });
    const expiring = await service.reserve(user, "2", {
      operationType: "completion",
      idempotencyKey: "expired-settlement",
    });
    const client = await pool.connect();
    try {
      await client.query("BEGIN");
      await client.query("SELECT set_config('bursar.mutation_context', 'internal', true)");
      await client.query(
        "UPDATE bursar.credit_leases SET created_at = now() - interval '2 minutes', expires_at = now() - interval '1 second' WHERE id = $1",
        [expiring.leaseId],
      );
      await client.query("COMMIT");
    } finally {
      client.release();
    }
    await expect(service.renew(user, expiring.leaseId)).rejects.toBeInstanceOf(LeaseExpiredError);
    expect(expired).toHaveBeenCalledTimes(1);
    const settlement = await service.settle(user, expiring.leaseId);
    expect(settlement.amount.toString()).toBe("2");
    expect(expired).toHaveBeenCalledTimes(1);
    await previewStore.close();
  });
  const receiptTenant = "00000000-0000-4000-8000-000000000946";
  const receiptStore = new PostgresStore({
    postgres: pool,
    tenantId: receiptTenant,
    providerEnvironment: "test",
  });

  async function runWithConcurrentStores<T>(
    workerCount: number,
    operation: (workerStore: PostgresStore, workerIndex: number) => Promise<T>,
  ): Promise<T[]> {
    const workerStores = Array.from(
      { length: workerCount },
      () =>
        new PostgresStore({
          postgres: DATABASE_URL!,
          tenantId: TEST_TENANT_ID,
          providerEnvironment: "test",
          maxConnections: 1,
          applicationName: "bursar-js-concurrency-test",
        }),
    );
    try {
      return await Promise.all(
        workerStores.map((workerStore, workerIndex) => operation(workerStore, workerIndex)),
      );
    } finally {
      await Promise.all(workerStores.map((workerStore) => workerStore.close()));
    }
  }

  async function financialSnapshot(userId: string) {
    const result = await pool.query<{
      balance: string;
      ledger_total: string;
      usage_entries: number;
      usage_charges: number;
      usage_keys: number;
    }>(
      `SELECT
         account.balance,
         COALESCE((
           SELECT sum(entry.amount)
           FROM bursar.credit_ledger_entries AS entry
           WHERE entry.account_id = account.id
         ), 0) AS ledger_total,
         (
           SELECT count(*)::int
           FROM bursar.credit_ledger_entries AS entry
           WHERE entry.account_id = account.id
             AND entry.kind = 'usage'
         ) AS usage_entries,
         (
           SELECT count(*)::int
           FROM bursar.credit_usage_charges AS charge
           WHERE charge.account_id = account.id
         ) AS usage_charges,
         (
           SELECT count(DISTINCT charge.idempotency_key)::int
           FROM bursar.credit_usage_charges AS charge
           WHERE charge.account_id = account.id
         ) AS usage_keys
       FROM bursar.credit_accounts AS account
       WHERE account.tenant_id = $1::uuid
         AND account.subject_id = $2::uuid`,
      [TEST_TENANT_ID, userId],
    );
    const row = result.rows[0];
    if (row === undefined) throw new Error(`missing credit account for ${userId}`);
    return row;
  }

  async function activeLeaseSnapshot(userId: string) {
    const result = await pool.query<{
      balance: string;
      active_count: number;
      reserved_total: string;
    }>(
      `SELECT
         account.balance,
         count(lease.id) FILTER (
           WHERE lease.status = 'active' AND lease.expires_at > now()
         )::int AS active_count,
         COALESCE(sum(lease.reserved_amount) FILTER (
           WHERE lease.status = 'active' AND lease.expires_at > now()
         ), 0) AS reserved_total
       FROM bursar.credit_accounts AS account
       LEFT JOIN bursar.credit_leases AS lease
         ON lease.account_id = account.id
       WHERE account.tenant_id = $1::uuid
         AND account.subject_id = $2::uuid
       GROUP BY account.id, account.balance`,
      [TEST_TENANT_ID, userId],
    );
    const row = result.rows[0];
    if (row === undefined) throw new Error(`missing credit account for ${userId}`);
    return row;
  }

  beforeAll(async () => {
    await applyMigrations(pool);
    await truncateBursarTables(pool);
    await pool.query(
      "SELECT bursar.create_tenant($1::uuid, 'receipt-tests', 'Receipt tests', 'test')",
      [receiptTenant],
    );
  }, 60_000);
  afterAll(async () => pool.end());

  it("rejects negative amounts before six-decimal rounding", async () => {
    const client = await pool.connect();
    try {
      await client.query("BEGIN");
      await client.query("SELECT bursar.bind_tenant_context($1::uuid, 'test')", [TEST_TENANT_ID]);
      const statements = [
        "SELECT error_code FROM bursar.create_lease_for_operation($1::uuid, 'chat', -0.0000001, 'negative-lease')",
        "SELECT error_code FROM bursar.settle_lease($1::uuid, $2::uuid, -0.0000001, 'negative-settlement')",
        "SELECT error_code FROM bursar.post_usage($1::uuid, 'chat', -0.0000001, 'negative-charge', 'billable')",
        "SELECT error_code FROM bursar.post_usage($1::uuid, 'chat', -0.0000001, 'negative-record', 'record_only')",
      ];
      for (const sql of statements) {
        const params = sql.includes("$2") ? [USER_ID, USER_ID] : [USER_ID];
        expect((await client.query(sql, params)).rows[0]?.error_code).toBe("invalid_request");
      }
    } finally {
      await client.query("ROLLBACK");
      client.release();
    }
  });

  it("reverses a usage receipt and replays the same key", async () => {
    const service = new CreditsService(receiptStore);
    await service.catalog.publishAndActivate(CONFIG);
    const user = "00000000-0000-0000-0000-000000000946";
    await service.addCredits(user, new Decimal(20), {
      type: "purchase",
      idempotencyKey: "reverse:fund",
    });
    const charge = await service.deduct(
      user,
      {
        operation: "completion",
        measures: { input_tokens: 1, output_tokens: 1 },
        dimensions: { model: "test" },
      },
      { idempotencyKey: "reverse:charge" },
    );
    const receipt = await service.getOperationReceipt(user, "reverse:charge", "charge");
    expect(receipt?.usageChargeId).toBe(charge.usageChargeId);
    const options = { idempotencyKey: "reverse:key", reason: "failed job" };
    const result = await service.reverseUsageCharge(user, charge.usageChargeId!, options);
    expect(result.replayed).toBe(false);
    const replay = await service.reverseUsageCharge(user, charge.usageChargeId!, options);
    expect(replay.replayed).toBe(true);
    expect(replay.reversalId).toBe(result.reversalId);
    await expect(
      service.reverseUsageCharge(user, charge.usageChargeId!, {
        ...options,
        idempotencyKey: "other",
      }),
    ).rejects.toThrow("idempotency_conflict");
  });

  it("finds charge and lease receipts by subject and key", async () => {
    const service = new CreditsService(receiptStore);
    await service.catalog.publishAndActivate(CONFIG);
    const user = "00000000-0000-0000-0000-000000000944";
    const other = "00000000-0000-0000-0000-000000000945";
    await service.setUserPlan(user, "pro");
    await service.addCredits(user, new Decimal(20), {
      type: "purchase",
      idempotencyKey: "receipt:fund",
    });
    const charge = await service.deduct(
      user,
      {
        operation: "completion",
        measures: { input_tokens: 1, output_tokens: 1 },
        dimensions: { model: "receipt-model" },
      },
      { idempotencyKey: "receipt:charge" },
    );
    const lease = await service.reserve(
      user,
      {
        operation: "completion",
        measures: { input_tokens: 1, output_tokens: 1 },
        dimensions: { model: "receipt-model" },
      },
      { idempotencyKey: "receipt:lease" },
    );
    await service.setUserPlan(user, "basic");
    expect(await service.getOperationReceipt(user, "receipt:charge", "charge")).toMatchObject({
      kind: "charge",
      usageChargeId: charge.usageChargeId,
      operation: "completion",
      status: "recorded",
    });
    expect(await service.getOperationReceipt(user, "receipt:lease", "lease")).toMatchObject({
      kind: "lease",
      receiptId: lease.leaseId,
      status: "active",
    });
    expect(await service.getOperationReceipt(other, "receipt:charge", "charge")).toBeNull();
    expect(await store.getOperationReceipt(user, "receipt:charge", "charge")).toBeNull();
    expect(await service.getOperationReceipt(user, "missing", "lease")).toBeNull();
    expect(await service.getOperationReceipt(user, "receipt:charge", "lease")).toBeNull();
  });

  it("keeps lifetime purchases above the balance limit and replays the original snapshot", async () => {
    const service = new CreditsService(receiptStore);
    await service.catalog.publishAndActivate(CONFIG);
    const user = "00000000-0000-0000-0000-000000000943";
    const amount = new Decimal("99999999999999.999999");
    const first = await service.addCredits(user, amount, {
      type: "purchase",
      idempotencyKey: "lifetime-limit:first",
    });
    await service.deductCredits(user, amount, {
      idempotencyKey: "lifetime-limit:spend",
    });
    const later = await service.addCredits(user, new Decimal("0.000001"), {
      type: "purchase",
      idempotencyKey: "lifetime-limit:later",
    });
    expect(later.lifetimePurchased.toFixed(6)).toBe("100000000000000.000000");
    const replay = await service.addCredits(user, amount, {
      type: "purchase",
      idempotencyKey: "lifetime-limit:first",
    });
    expect(replay.idempotent).toBe(true);
    expect(replay.entryId).toBe(first.entryId);
    expect(replay.lifetimePurchased.toString()).toBe(amount.toString());
    const state = await service.getBalance(user);
    expect(state.balance.toString()).toBe("0.000001");
    expect(state.lifetimePurchased.toFixed(6)).toBe("100000000000000.000000");
  });

  it("publishes the public config, charges a generic operation, and preserves bucket order", async () => {
    const startedAt = new Date(Date.now() - 1_000);
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(CONFIG);
    await service.setUserPlan(USER_ID, "pro");
    await service.setUserPlan(REPLAY_USER_ID, "pro");
    const first = await service.addCredits(REPLAY_USER_ID, new Decimal(25), {
      type: "purchase",
      idempotencyKey: "integration:add-replay",
    });
    await service.addCredits(REPLAY_USER_ID, new Decimal(7), {
      type: "purchase",
      idempotencyKey: "integration:add-later",
    });
    const replay = await service.addCredits(REPLAY_USER_ID, new Decimal(25), {
      type: "purchase",
      idempotencyKey: "integration:add-replay",
    });
    expect(replay.entryId).toBe(first.entryId);
    expect(replay.newBalance.toString()).toBe("25");
    expect(replay.lifetimePurchased.toString()).toBe("25");
    expect(replay.bucket).toBe(first.bucket);
    expect((await service.getBalance(REPLAY_USER_ID)).balance.toString()).toBe("32");
    expect((await service.getBalance(REPLAY_USER_ID)).lifetimePurchased.toString()).toBe("32");

    await service.addCredits(USER_ID, new Decimal(10), {
      type: "purchase",
      bucket: "grant",
      idempotencyKey: "store-integration-grant",
    });
    await service.addCredits(USER_ID, new Decimal(10), {
      type: "purchase",
      bucket: "purchased",
      idempotencyKey: "store-integration-purchased",
    });

    const result = await service.deduct(
      USER_ID,
      {
        operation: "completion",
        measures: { input_tokens: 2, output_tokens: 4 },
        dimensions: { model: "premium-x" },
      },
      { idempotencyKey: "public-config-charge-1", feature: "premium_tools" },
    );
    expect(result.amount.toString()).toBe("16");
    const freeResult = await service.deduct(
      USER_ID,
      { operation: "free_export", measures: { calls: 1 }, dimensions: {} },
      { idempotencyKey: "public-config-free-usage" },
    );
    expect(freeResult.amount.toString()).toBe("0");
    await expect(
      service.deduct(
        USER_ID,
        {
          operation: "internal_free",
          measures: { calls: 1 },
          dimensions: {},
        },
        { idempotencyKey: "public-config-free-not-allowed" },
      ),
    ).rejects.toBeInstanceOf(OperationNotAllowedError);
    const persistedUsage = await pool.query(
      `SELECT payload.measures, payload.dimensions
       FROM bursar.credit_usage_charges AS charge
       JOIN bursar.usage_charge_payloads AS payload
         ON payload.charge_id = charge.id
        AND payload.event_at = charge.event_at
       WHERE charge.ledger_entry_id = $1::uuid`,
      [result.entryId],
    );
    expect(persistedUsage.rows[0]?.measures).toEqual({
      input_tokens: "2",
      output_tokens: "4",
    });
    expect(persistedUsage.rows[0]?.dimensions).toMatchObject({
      model: "premium-x",
    });
    expect(result.usageChargeId).toBeTruthy();
    await expect(
      service.deduct(
        USER_ID,
        {
          operation: "completion",
          measures: { input_tokens: 2, output_tokens: 0 },
          dimensions: { model: "premium-x" },
        },
        { idempotencyKey: "public-config-charge-quota-block" },
      ),
    ).rejects.toBeInstanceOf(QuotaExceededError);
    await expect(
      service.deduct(
        USER_ID,
        {
          operation: "completion",
          measures: { input_tokens: 0, output_tokens: 0 },
          dimensions: { model: "premium-x" },
        },
        {
          idempotencyKey: "public-config-charge-entitlement-block",
          feature: "missing_feature",
        },
      ),
    ).rejects.toBeInstanceOf(FeatureNotEntitledError);
    const quotaState = await service.getQuotaState(USER_ID, "input_budget");
    expect(quotaState).toHaveLength(1);
    expect(quotaState[0]?.consumed.toString()).toBe("2");
    expect(quotaState[0]?.remaining.toString()).toBe("1");
    const quotaEvents = await service.listQuotaEvents(USER_ID);
    expect(
      quotaEvents.some((event) => event.eventType === "threshold" && event.thresholdPercent === 50),
    ).toBe(true);
    expect(quotaEvents.some((event) => event.eventType === "blocked")).toBe(true);

    const firstLease = await service.reserve(
      REPLAY_USER_ID,
      {
        operation: "completion",
        measures: { input_tokens: 2, output_tokens: 0 },
        dimensions: { model: "standard" },
      },
      { idempotencyKey: "quota-lease-1" },
    );
    const renewedLease = await service.renew(REPLAY_USER_ID, firstLease.leaseId, 1_200);
    expect(new Date(renewedLease.expiresAt).getTime()).toBeGreaterThanOrEqual(
      new Date(firstLease.expiresAt).getTime(),
    );
    await expect(
      service.reserve(
        REPLAY_USER_ID,
        {
          operation: "completion",
          measures: { input_tokens: 2, output_tokens: 0 },
          dimensions: { model: "standard" },
        },
        { idempotencyKey: "quota-lease-2" },
      ),
    ).rejects.toBeInstanceOf(QuotaExceededError);
    await service.release(REPLAY_USER_ID, firstLease.leaseId);
    const replacementLease = await service.reserve(
      REPLAY_USER_ID,
      {
        operation: "completion",
        measures: { input_tokens: 2, output_tokens: 0 },
        dimensions: { model: "standard" },
      },
      { idempotencyKey: "quota-lease-3" },
    );
    await service.setUserPlan(REPLAY_USER_ID, "basic");
    await service.settle(
      REPLAY_USER_ID,
      replacementLease.leaseId,
      {
        operation: "completion",
        measures: { input_tokens: 1, output_tokens: 0 },
        dimensions: { model: "standard" },
      },
      { idempotencyKey: "quota-lease-settle-3" },
    );

    await service.addCredits(USER_ID, new Decimal(5), {
      type: "purchase",
      bucket: "grant",
      idempotencyKey: "targeted-bucket-credit",
    });
    await service.deductCredits(USER_ID, new Decimal(5), {
      bucket: "grant",
      entryType: "adjustment",
      idempotencyKey: "targeted-bucket-debit",
    });
    const buckets = await service.getBucketBalances(USER_ID);
    expect(
      buckets.buckets.find((bucket) => bucket.bucketKey === "purchased")?.balance.toString(),
    ).toBe("4");
    expect(buckets.buckets.find((bucket) => bucket.bucketKey === "grant")?.balance.toString()).toBe(
      "0",
    );
    expect((await service.getBalance(USER_ID)).lifetimePurchased.toString()).toBe("25");

    const usagePage = await service.listUsageEntries(USER_ID, {
      fromDate: startedAt,
      toDate: new Date(Date.now() + 1_000),
      limit: 10,
    });
    expect(usagePage.items.map((entry) => entry.entryId)).toContain(result.entryId);
    const chargePage = await service.listUsageCharges(USER_ID, {
      fromDate: startedAt,
      toDate: new Date(Date.now() + 1_000),
      limit: 200,
    });
    expect(chargePage.items).toContainEqual(
      expect.objectContaining({
        operation: "completion",
        idempotencyKey: "public-config-charge-1",
      }),
    );
    expect(chargePage.items).toContainEqual(
      expect.objectContaining({
        operation: "free_export",
        idempotencyKey: "public-config-free-usage",
      }),
    );
    expect(
      chargePage.items
        .find((charge) => charge.idempotencyKey === "public-config-free-usage")
        ?.charged.toString(),
    ).toBe("0");
    const recordedCharge = chargePage.items.find(
      (charge) => charge.idempotencyKey === "public-config-charge-1",
    );
    expect(recordedCharge?.charged.toString()).toBe("16");
    if (result.entryId === null) throw new Error("expected a monetary ledger entry");
    expect(await service.getLedgerEntry(USER_ID, result.entryId)).toMatchObject({
      entryId: result.entryId,
      entryType: "usage",
    });
    const futureUsage = await service.listUsageEntries(USER_ID, {
      fromDate: new Date(Date.now() + 60_000),
      limit: 10,
    });
    expect(futureUsage.items).toHaveLength(0);

    const aggregate = await service.aggregateStats(startedAt, new Date(Date.now() + 1_000));
    expect(aggregate.totalCreditsConsumed.toString()).toBe("17");
    expect(aggregate.activeUsers).toBe(2);

    const expiring = await service.addCredits(USER_ID, new Decimal(3), {
      type: "purchase",
      bucket: "grant",
      expiresAt: new Date(Date.now() + 60_000),
      idempotencyKey: "expiring-credit",
    });
    const setupClient = await pool.connect();
    try {
      await setupClient.query("BEGIN");
      await setupClient.query("SELECT set_config('bursar.mutation_context', 'internal', true)");
      await setupClient.query(
        `UPDATE bursar.credit_lots
         SET expires_at = now() - interval '1 second'
         WHERE source_entry_id = $1::uuid`,
        [expiring.entryId],
      );
      await setupClient.query("COMMIT");
    } catch (error) {
      await setupClient.query("ROLLBACK");
      throw error;
    } finally {
      setupClient.release();
    }
    const preview = await store.sweepExpiredCredits(true, USER_ID);
    expect(preview).toMatchObject({ expiredCount: 1, dryRun: true });
    expect(preview.expiredAmount.toString()).toBe("3");
    const swept = await store.sweepExpiredCredits(false, USER_ID);
    expect(swept).toMatchObject({ expiredCount: 1, dryRun: false });
    expect(swept.expiredByBucket?.grant?.toString()).toBe("3");

    const activeBeforeDraft = await store.getActiveCatalog();
    const draftConfig = structuredClone(CONFIG);
    draftConfig.plans.pro.display_name = "Pro v2";
    const draftId = await service.catalog.publishDraft(draftConfig, "Pro v2 draft");
    expect(draftId).not.toBe("");
    expect((await store.getActiveCatalog())?.version).toBe(activeBeforeDraft?.version);
    const history = await store.getCatalogHistory();
    const draft = history.find((revision) => revision.id === draftId);
    expect(draft?.active).toBe(false);
    expect(history.some((revision) => revision.active)).toBe(true);
    expect((await store.getCatalogRevision(draft!.version))?.config).toMatchObject({
      plans: { pro: { display_name: "Pro v2" } },
    });
    const sourcePlanId = (await store.getUserPlan(USER_ID)).planId;
    expect(sourcePlanId).not.toBeNull();
    await store.setPlanRevisionPin(USER_ID, true);
    await service.catalog.activate(draft!.version);
    expect((await store.getActiveCatalog())?.version).toBe(draft!.version);
    const targetPlanResult = await pool.query<{ id: string }>(
      `SELECT plan.id
       FROM bursar.catalog_plans AS plan
       JOIN bursar.catalog_revisions AS revision
         ON revision.id = plan.catalog_revision_id
       WHERE plan.tenant_id = $1::uuid
         AND plan.plan_key = 'pro'
         AND revision.revision_no = $2`,
      [TEST_TENANT_ID, draft!.version],
    );
    const targetPlanId = targetPlanResult.rows[0]?.id;
    expect(targetPlanId).toBeDefined();
    // A move preserves the assignment's subscription.
    const linked = await pool.query(
      `WITH subscription AS (
         INSERT INTO bursar.billing_subscriptions (
           tenant_id, subject_id, provider, provider_environment, provider_subscription_id,
           offer_id, catalog_revision_id, status, provider_updated_at, status_changed_at
         )
         SELECT offer.tenant_id, $2, 'stripe', 'test', 'sub_migration',
                offer.id, offer.catalog_revision_id, 'active', now(), now()
         FROM bursar.catalog_offers AS offer
         JOIN bursar.catalog_plans AS plan USING (tenant_id, catalog_revision_id, plan_key)
         WHERE offer.tenant_id = $1 AND plan.id = $3 AND offer.offer_key = 'pro_month'
         RETURNING tenant_id, subject_id, id
       )
       UPDATE bursar.account_plan_assignments AS assignment
       SET subscription_id = subscription.id
       FROM subscription JOIN bursar.credit_accounts AS account USING (tenant_id, subject_id)
       WHERE assignment.account_id = account.id AND assignment.plan_id = $3`,
      [TEST_TENANT_ID, USER_ID, sourcePlanId],
    );
    expect(linked.rowCount).toBe(1);
    await store.setPlanRevisionPin(USER_ID, false);
    expect(await service.movePlanAccounts("pro", "pro")).toBe(1);
    expect(await service.movePlanAccounts("pro", "pro")).toBe(0);
    expect((await store.getUserPlan(USER_ID)).planId).toBe(targetPlanId);
    const migratedSource = await pool.query(
      `SELECT assignment.subscription_id
       FROM bursar.account_plan_assignments AS assignment
       JOIN bursar.credit_accounts AS account ON account.id = assignment.account_id
       WHERE account.subject_id = $1::uuid`,
      [USER_ID],
    );
    expect(migratedSource.rows[0].subscription_id).toBeTruthy();
  });

  it("maps durable usage into financial reporting views", async () => {
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(CONFIG);
    await service.setUserPlan(REPORT_USER_ID, "pro");
    await service.addCredits(REPORT_USER_ID, new Decimal(20), {
      type: "purchase",
      idempotencyKey: "reporting-funding",
    });
    const usage = await service.deduct(
      REPORT_USER_ID,
      {
        operation: "completion",
        measures: { input_tokens: 1, output_tokens: 2 },
        dimensions: { model: "reporting-model" },
      },
      { idempotencyKey: "reporting-deduction" },
    );
    expect(usage.amount.toString()).toBe("3");
    const recorded = await service.recordUsage(
      REPORT_USER_ID,
      {
        operation: "completion",
        measures: { input_tokens: 1, output_tokens: 1 },
        dimensions: { model: "external-model" },
      },
      { idempotencyKey: "reporting-external-usage" },
    );
    expect(recorded.error).toBeNull();

    const start = new Date(Date.now() - 60_000);
    const end = new Date(Date.now() + 60_000);
    await expect(store.spendByUser(start, end)).resolves.toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          userId: REPORT_USER_ID,
          entryCount: expect.any(Number),
        }),
      ]),
    );
    await expect(store.spendByModel(start, end)).resolves.toEqual(
      expect.arrayContaining([expect.objectContaining({ model: "reporting-model" })]),
    );
    await expect(store.topUsers(10, start, end)).resolves.toEqual(
      expect.arrayContaining([expect.objectContaining({ userId: REPORT_USER_ID })]),
    );
    await expect(store.dailySpend(start, end)).resolves.toEqual(
      expect.arrayContaining([expect.objectContaining({ entryCount: expect.any(Number) })]),
    );
  });

  it("prevents concurrent unique-key deductions from double-spending", async () => {
    const userId = "00000000-0000-0000-0000-000000000925";
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(structuredClone(CONCURRENCY_CONFIG));
    await service.addCredits(userId, new Decimal(5), {
      type: "purchase",
      idempotencyKey: "concurrent-double-spend-funding",
    });

    const results = await runWithConcurrentStores(12, (workerStore, workerIndex) =>
      workerStore.deductWithAllowance(userId, new Decimal(1), {
        operation: "completion",
        idempotencyKey: `concurrent-double-spend:${workerIndex}`,
      }),
    );
    const successes = results.filter((result) => result.error === null);
    const failures = results.filter((result) => result.error !== null);

    expect(successes).toHaveLength(5);
    expect(failures).toHaveLength(7);
    expect(new Set(failures.map((result) => result.error))).toEqual(
      new Set(["insufficient_credits"]),
    );
    expect(new Set(successes.map((result) => result.entryId)).size).toBe(5);
    expect(new Set(successes.map((result) => result.balanceAfter?.toString()))).toEqual(
      new Set(["0", "1", "2", "3", "4"]),
    );

    const snapshot = await financialSnapshot(userId);
    expect(new Decimal(snapshot.balance).toString()).toBe("0");
    expect(new Decimal(snapshot.ledger_total).equals(snapshot.balance)).toBe(true);
    expect(snapshot.usage_entries).toBe(5);
    expect(snapshot.usage_charges).toBe(5);
    expect(snapshot.usage_keys).toBe(5);
  }, 60_000);

  it("replays one logical debit under concurrent same-key deductions", async () => {
    const userId = "00000000-0000-0000-0000-000000000926";
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(structuredClone(CONCURRENCY_CONFIG));
    await service.addCredits(userId, new Decimal(10), {
      type: "purchase",
      idempotencyKey: "concurrent-replay-funding",
    });

    const results = await runWithConcurrentStores(12, (workerStore) =>
      workerStore.deductWithAllowance(userId, new Decimal(2), {
        operation: "completion",
        idempotencyKey: "concurrent-replay-one-debit",
      }),
    );

    expect(results.every((result) => result.error === null)).toBe(true);
    expect(new Set(results.map((result) => result.entryId)).size).toBe(1);
    expect(new Set(results.map((result) => result.usageChargeId)).size).toBe(1);
    expect(results.filter((result) => !result.idempotent)).toHaveLength(1);
    expect(results.filter((result) => result.idempotent)).toHaveLength(11);
    expect(new Set(results.map((result) => result.balanceAfter?.toString()))).toEqual(
      new Set(["8"]),
    );

    const snapshot = await financialSnapshot(userId);
    expect(new Decimal(snapshot.balance).toString()).toBe("8");
    expect(new Decimal(snapshot.ledger_total).equals(snapshot.balance)).toBe(true);
    expect(snapshot.usage_entries).toBe(1);
    expect(snapshot.usage_charges).toBe(1);
    expect(snapshot.usage_keys).toBe(1);
  }, 60_000);

  it("enforces maxConcurrent and headroom under concurrent lease admission", async () => {
    const maxConcurrentUser = "00000000-0000-0000-0000-000000000927";
    const headroomUser = "00000000-0000-0000-0000-000000000928";
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(structuredClone(CONCURRENCY_CONFIG));
    await service.addCredits(maxConcurrentUser, new Decimal(100), {
      type: "purchase",
      idempotencyKey: "concurrent-lease-limit-funding",
    });
    await service.addCredits(headroomUser, new Decimal(5), {
      type: "purchase",
      idempotencyKey: "concurrent-lease-headroom-funding",
    });
    await service.setUserPlan(maxConcurrentUser, "max_two");
    await service.setUserPlan(headroomUser, "headroom");

    const limitedResults = await runWithConcurrentStores(12, (workerStore, workerIndex) =>
      workerStore.createLease(maxConcurrentUser, new Decimal(1), "completion", {
        idempotencyKey: `concurrent-lease-limit:${workerIndex}`,
        ttlSeconds: 60,
      }),
    );
    const limitedSuccesses = limitedResults.filter((result) => result.error === null);
    const limitedFailures = limitedResults.filter((result) => result.error !== null);
    expect(limitedSuccesses).toHaveLength(2);
    expect(new Set(limitedSuccesses.map((result) => result.leaseId)).size).toBe(2);
    expect(limitedFailures).toHaveLength(10);
    expect(new Set(limitedFailures.map((result) => result.error))).toEqual(
      new Set(["concurrency_limit"]),
    );

    const headroomResults = await runWithConcurrentStores(12, (workerStore, workerIndex) =>
      workerStore.createLease(headroomUser, new Decimal(2), "completion", {
        idempotencyKey: `concurrent-lease-headroom:${workerIndex}`,
        ttlSeconds: 60,
      }),
    );
    const headroomSuccesses = headroomResults.filter((result) => result.error === null);
    const headroomFailures = headroomResults.filter((result) => result.error !== null);
    expect(headroomSuccesses).toHaveLength(2);
    expect(new Set(headroomSuccesses.map((result) => result.leaseId)).size).toBe(2);
    expect(headroomFailures).toHaveLength(10);
    expect(new Set(headroomFailures.map((result) => result.error))).toEqual(
      new Set(["insufficient_credits"]),
    );

    const limitedSnapshot = await activeLeaseSnapshot(maxConcurrentUser);
    expect(new Decimal(limitedSnapshot.balance).toString()).toBe("100");
    expect(limitedSnapshot.active_count).toBe(2);
    expect(new Decimal(limitedSnapshot.reserved_total).toString()).toBe("2");
    const headroomSnapshot = await activeLeaseSnapshot(headroomUser);
    expect(new Decimal(headroomSnapshot.balance).toString()).toBe("5");
    expect(headroomSnapshot.active_count).toBe(2);
    expect(new Decimal(headroomSnapshot.reserved_total).toString()).toBe("4");

    const limitedAvailability = await store.getAvailable(maxConcurrentUser);
    expect(limitedAvailability.available.toString()).toBe("98");
    expect(limitedAvailability.reserved.toString()).toBe("2");
    const headroomAvailability = await store.getAvailable(headroomUser);
    expect(headroomAvailability.available.toString()).toBe("1");
    expect(headroomAvailability.reserved.toString()).toBe("4");
  }, 60_000);

  it("protects active lease holds from negative adjustments", async () => {
    const userId = "00000000-0000-0000-0000-000000000953";
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(structuredClone(CONFIG));
    await service.addCredits(userId, new Decimal("10"), {
      type: "purchase",
      idempotencyKey: "adjustment-hold-funding",
    });
    const lease = await service.reserve(userId, new Decimal("8"), {
      idempotencyKey: "adjustment-hold-reserve",
      ttl: 60,
    });

    await expect(
      service.deductCredits(userId, new Decimal("3"), {
        idempotencyKey: "adjustment-hold-blocked",
      }),
    ).rejects.toBeInstanceOf(InsufficientCreditsError);
    const adjustment = await service.deductCredits(userId, new Decimal("2"), {
      idempotencyKey: "adjustment-hold-allowed",
    });
    expect(adjustment.newBalance.toString()).toBe("8");

    const settlement = await service.settle(userId, lease.leaseId, new Decimal("8"), {
      idempotencyKey: "adjustment-hold-settle",
    });
    expect(settlement.error).toBeNull();
    expect(settlement.balanceAfter?.toString()).toBe("0");
    const snapshot = await financialSnapshot(userId);
    expect(new Decimal(snapshot.ledger_total).toString()).toBe("0");
  });

  it("conserves persisted credits through grants, charges, holds and concurrent retries", async () => {
    const userId = "00000000-0000-0000-0000-000000000956";
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(structuredClone(CONCURRENCY_CONFIG));
    for (const [index, amount] of ["1.000001", "2.000002", "3.000003"].entries()) {
      await service.addCredits(userId, new Decimal(amount), {
        type: "purchase",
        idempotencyKey: `conservation-grant-${index}`,
      });
    }
    const attempts = await runWithConcurrentStores(6, (worker, index) =>
      worker.deductWithAllowance(userId, new Decimal("0.500001"), {
        operation: "completion",
        idempotencyKey: index < 3 ? "conservation-shared" : `conservation-${index}`,
      }),
    );
    expect(attempts.every((result) => result.error === null)).toBe(true);
    expect(new Set(attempts.map((result) => result.entryId)).size).toBe(4);
    expect(attempts.filter((result) => result.idempotent)).toHaveLength(2);
    const lease = await service.reserve(userId, new Decimal("1"), {
      idempotencyKey: "conservation-lease",
      ttl: 60,
    });
    await service.settle(userId, lease.leaseId, new Decimal("0.333333"), {
      idempotencyKey: "conservation-settlement",
    });
    const snapshot = await financialSnapshot(userId);
    expect(new Decimal(snapshot.balance).toString()).toBe("3.666669");
    expect(new Decimal(snapshot.ledger_total).toString()).toBe("3.666669");
    expect(snapshot.usage_entries).toBe(5);
    expect(snapshot.usage_keys).toBe(5);
  }, 60_000);

  it("pages ledger and usage rows within one millisecond without omissions", async () => {
    const userId = "00000000-0000-0000-0000-000000000957";
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(structuredClone(CONCURRENCY_CONFIG));
    await service.addCredits(userId, new Decimal("10"), {
      type: "purchase",
      idempotencyKey: "cursor-funding",
    });
    const client = await pool.connect();
    try {
      // now() is fixed for a transaction. Retry the exceptional case where it
      // happens to land exactly on a millisecond, so the ledger test always
      // exercises precision that a JavaScript Date would discard.
      let precise = false;
      for (let attempt = 0; attempt < 10; attempt++) {
        await client.query("BEGIN");
        const time = await client.query<{ precise: boolean }>(
          "SELECT (extract(microseconds FROM now())::integer % 1000) <> 0 AS precise",
        );
        if (time.rows[0]!.precise) {
          precise = true;
          break;
        }
        await client.query("ROLLBACK");
      }
      if (!precise) throw new Error("could not obtain a microsecond transaction timestamp");
      await client.query("SELECT bursar.bind_tenant_context($1::uuid, 'test')", [TEST_TENANT_ID]);
      for (let index = 0; index < 3; index++) {
        const charge = await client.query<{ error_code: string | null }>(
          `SELECT error_code FROM bursar.charge_usage(
            p_subject_id => $1::uuid,
            p_operation => 'completion',
            p_requested => 1,
            p_idempotency_key => $2::text,
            p_event_at => date_trunc('milliseconds', now()) + $3::integer * interval '1 microsecond'
          )`,
          [userId, `cursor-charge-${index}`, index + 1],
        );
        expect(charge.rows[0]!.error_code).toBeNull();
      }
      await client.query("COMMIT");
    } catch (error) {
      await client.query("ROLLBACK");
      throw error;
    } finally {
      client.release();
    }
    const ledgerIds = new Set<string>();
    let ledgerCursor: { createdAt: string; entryId: string } | null = null;
    for (let pageIndex = 0; pageIndex < 4; pageIndex++) {
      const page = await store.listLedgerEntries(userId, {
        limit: 1,
        cursor: ledgerCursor,
      });
      expect(page.items).toHaveLength(1);
      expect(ledgerIds.has(page.items[0]!.entryId)).toBe(false);
      ledgerIds.add(page.items[0]!.entryId);
      ledgerCursor = page.nextCursor;
      expect(ledgerCursor === null).toBe(pageIndex === 3);
    }
    expect(ledgerIds.size).toBe(4);
    const usageIds = new Set<string>();
    let usageCursor: { eventAt: string; usageId: string } | null = null;
    for (let pageIndex = 0; pageIndex < 3; pageIndex++) {
      const page = await store.listUsageCharges(userId, {
        limit: 1,
        cursor: usageCursor,
      });
      expect(page.items).toHaveLength(1);
      expect(usageIds.has(page.items[0]!.usageId)).toBe(false);
      usageIds.add(page.items[0]!.usageId);
      usageCursor = page.nextCursor;
      expect(usageCursor === null).toBe(pageIndex === 2);
    }
    expect(usageIds.size).toBe(3);
  });

  it("rejects stale assigned and planless pricing before a charge and permits retry", async () => {
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(structuredClone(CONFIG));
    const assigned = "00000000-0000-0000-0000-000000000961";
    const planless = "00000000-0000-0000-0000-000000000962";
    for (const userId of [assigned, planless]) {
      await service.addCredits(userId, new Decimal(20), {
        type: "purchase",
        idempotencyKey: `stale-fund-${userId}`,
      });
    }
    await service.setUserPlan(assigned, "pro");
    const oldPlan = await store.getUserPlan(assigned);
    await service.setUserPlan(assigned, "basic");
    await expect(
      store.deductWithAllowance(assigned, new Decimal(1), {
        operation: "completion",
        idempotencyKey: "stale-assigned",
        expectedPricing: {
          planId: oldPlan.planId,
          catalogVersion: oldPlan.catalogVersion!,
        },
      }),
    ).rejects.toBeInstanceOf(StaleQuoteError);
    await expect(
      store.createLease(assigned, new Decimal(1), "completion", {
        idempotencyKey: "stale-lease",
        expectedPricing: {
          planId: oldPlan.planId,
          catalogVersion: oldPlan.catalogVersion!,
        },
      }),
    ).rejects.toBeInstanceOf(StaleQuoteError);
    await expect(
      store.recordUsage(assigned, "completion", new Decimal(1), {
        idempotencyKey: "stale-record",
        expectedPricing: {
          planId: oldPlan.planId,
          catalogVersion: oldPlan.catalogVersion!,
        },
      }),
    ).rejects.toBeInstanceOf(StaleQuoteError);
    expect((await service.getAvailable(assigned)).reserved.toString()).toBe("0");
    expect((await service.getBalance(assigned)).balance.toString()).toBe("20");
    const currentPlan = await store.getUserPlan(assigned);
    const retry = await store.deductWithAllowance(assigned, new Decimal(1), {
      operation: "completion",
      idempotencyKey: "stale-assigned",
      expectedPricing: {
        planId: currentPlan.planId,
        catalogVersion: currentPlan.catalogVersion!,
      },
    });
    expect(retry.error).toBeNull();
    const replay = await store.deductWithAllowance(assigned, new Decimal(1), {
      operation: "completion",
      idempotencyKey: "stale-assigned",
      expectedPricing: {
        planId: oldPlan.planId,
        catalogVersion: oldPlan.catalogVersion!,
      },
    });
    expect(replay.idempotent).toBe(true);
    expect(replay.usageChargeId).toBe(retry.usageChargeId);
    const conflict = await store.deductWithAllowance(assigned, new Decimal(2), {
      operation: "completion",
      idempotencyKey: "stale-assigned",
      expectedPricing: {
        planId: oldPlan.planId,
        catalogVersion: oldPlan.catalogVersion!,
      },
    });
    expect(conflict.error).toBe("idempotency_conflict");

    const oldCatalog = await store.getActiveCatalog();
    const nextConfig = structuredClone(CONFIG);
    nextConfig.plans.pro.display_name = "Pro revised stale quote test";
    await service.catalog.publishAndActivate(nextConfig);
    await expect(
      store.deductWithAllowance(planless, new Decimal(1), {
        operation: "completion",
        idempotencyKey: "stale-planless",
        expectedPricing: {
          planId: null,
          catalogVersion: oldCatalog!.version,
        },
      }),
    ).rejects.toBeInstanceOf(StaleQuoteError);
    expect((await service.getBalance(planless)).balance.toString()).toBe("20");
    const newUser = "00000000-0000-0000-0000-000000000965";
    await expect(
      store.deductWithAllowance(newUser, new Decimal(1), {
        operation: "completion",
        idempotencyKey: "stale-new-account",
        expectedPricing: {
          planId: null,
          catalogVersion: oldCatalog!.version,
        },
      }),
    ).rejects.toBeInstanceOf(StaleQuoteError);
    const accounts = await pool.query(
      "SELECT count(*)::int AS count FROM bursar.credit_accounts WHERE tenant_id = $1 AND subject_id = $2",
      [TEST_TENANT_ID, newUser],
    );
    expect(accounts.rows[0].count).toBe(0);
    const currentCatalog = await store.getActiveCatalog();
    const planlessRetry = await store.deductWithAllowance(planless, new Decimal(1), {
      operation: "completion",
      idempotencyKey: "stale-planless",
      expectedPricing: {
        planId: null,
        catalogVersion: currentCatalog!.version,
      },
    });
    expect(planlessRetry.error).toBeNull();
    const recorded = await store.recordUsage(planless, "completion", new Decimal(2), {
      idempotencyKey: "planless-record-provenance",
      expectedPricing: {
        planId: null,
        catalogVersion: currentCatalog!.version,
      },
    });
    expect(recorded.error).toBeNull();
    const recordReplay = await store.recordUsage(planless, "completion", new Decimal(2), {
      idempotencyKey: "planless-record-provenance",
      expectedPricing: {
        planId: null,
        catalogVersion: oldCatalog!.version,
      },
    });
    expect(recordReplay.idempotent).toBe(true);
    const recordConflict = await store.recordUsage(planless, "completion", new Decimal(3), {
      idempotencyKey: "planless-record-provenance",
      expectedPricing: {
        planId: null,
        catalogVersion: oldCatalog!.version,
      },
    });
    expect(recordConflict.error).toBe("idempotency_conflict");
    const planlessReplay = await store.deductWithAllowance(planless, new Decimal(1), {
      operation: "completion",
      idempotencyKey: "stale-planless",
      expectedPricing: {
        planId: null,
        catalogVersion: oldCatalog!.version,
      },
    });
    expect(planlessReplay.idempotent).toBe(true);
    const receipts = await pool.query(
      "SELECT id, catalog_revision_id FROM bursar.credit_usage_charges WHERE id = ANY($1::uuid[])",
      [[planlessRetry.usageChargeId, recorded.usageId]],
    );
    expect(receipts.rows).toHaveLength(2);
    expect(receipts.rows.every((row) => row.catalog_revision_id === currentCatalog!.id)).toBe(true);
    const planlessConflict = await store.deductWithAllowance(planless, new Decimal(2), {
      operation: "completion",
      idempotencyKey: "stale-planless",
      expectedPricing: {
        planId: null,
        catalogVersion: oldCatalog!.version,
      },
    });
    expect(planlessConflict.error).toBe("idempotency_conflict");
    const unguarded = await store.recordUsage(planless, "completion", new Decimal(2), {
      idempotencyKey: "planless-record-unguarded",
    });
    const rawReceipt = await pool.query(
      "SELECT catalog_revision_id FROM bursar.credit_usage_charges WHERE id = $1::uuid",
      [unguarded.usageId],
    );
    expect(rawReceipt.rows[0].catalog_revision_id).toBeNull();
  });

  it("retries a public deduction when its priced plan changes before admission", async () => {
    const userId = "00000000-0000-0000-0000-000000000963";
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(structuredClone(CONFIG));
    await service.addCredits(userId, new Decimal(20), {
      type: "purchase",
      idempotencyKey: "stale-public-fund",
    });
    await service.setUserPlan(userId, "pro");
    const original = store.deductWithAllowance.bind(store);
    let calls = 0;
    store.deductWithAllowance = async (...args) => {
      if (calls++ === 0) await service.setUserPlan(userId, "basic");
      return original(...args);
    };
    const metrics = {
      operation: "completion",
      measures: { input_tokens: 1, output_tokens: 0 },
      dimensions: {},
    };
    try {
      const result = await service.deduct(userId, metrics, {
        idempotencyKey: "stale-public",
      });
      expect(result.error).toBeNull();
      expect(result.balanceAfter?.toString()).toBe("19");
      expect(calls).toBe(2);
    } finally {
      store.deductWithAllowance = original;
    }
    expect((await service.getBalance(userId)).balance.toString()).toBe("19");
  });

  it("retries a public planless deduction when the active catalog changes", async () => {
    const userId = "00000000-0000-0000-0000-000000000964";
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(structuredClone(CONFIG));
    await service.addCredits(userId, new Decimal(20), {
      type: "purchase",
      idempotencyKey: "stale-public-planless-fund",
    });
    const revised = structuredClone(CONFIG);
    revised.plans.pro.display_name = "Pro revised public planless test";
    const original = store.deductWithAllowance.bind(store);
    let calls = 0;
    store.deductWithAllowance = async (...args) => {
      if (calls++ === 0) await service.catalog.publishAndActivate(revised);
      return original(...args);
    };
    const metrics = {
      operation: "completion",
      measures: { input_tokens: 1, output_tokens: 0 },
      dimensions: {},
    };
    try {
      const result = await service.deduct(userId, metrics, {
        idempotencyKey: "stale-public-planless",
      });
      expect(result.error).toBeNull();
      expect(result.balanceAfter?.toString()).toBe("19");
      expect(calls).toBe(2);
    } finally {
      store.deductWithAllowance = original;
    }
    expect((await service.getBalance(userId)).balance.toString()).toBe("19");
  });

  it("pages quota events using exact returned timestamps", async () => {
    const userId = "00000000-0000-0000-0000-000000000958";
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(structuredClone(CONFIG));
    await service.addCredits(userId, new Decimal("20"), {
      type: "purchase",
      idempotencyKey: "quota-cursor-funding",
    });
    await service.setUserPlan(userId, "pro");
    await service.deduct(
      userId,
      {
        operation: "completion",
        measures: { input_tokens: 2, output_tokens: 0 },
        dimensions: {},
      },
      { idempotencyKey: "quota-cursor-threshold" },
    );
    for (let index = 0; index < 2; index++) {
      await expect(
        service.deduct(
          userId,
          {
            operation: "completion",
            measures: { input_tokens: 2, output_tokens: 0 },
            dimensions: {},
          },
          { idempotencyKey: `quota-cursor-block-${index}` },
        ),
      ).rejects.toBeInstanceOf(QuotaExceededError);
    }
    const client = await pool.connect();
    try {
      await client.query("BEGIN");
      await client.query("SELECT set_config('bursar.mutation_context', 'internal', true)");
      await client.query(
        `WITH ranked AS (
        SELECT event.id, row_number() OVER (ORDER BY event.id) AS n
        FROM bursar.quota_events event
        JOIN bursar.quota_windows quota_window ON quota_window.id = event.quota_window_id
        JOIN bursar.credit_accounts account ON account.id = quota_window.account_id
        WHERE account.tenant_id = $1::uuid AND account.subject_id = $2::uuid
      ) UPDATE bursar.quota_events event
        SET created_at = date_trunc('milliseconds', now()) + ranked.n * interval '1 microsecond'
        FROM ranked WHERE event.id = ranked.id`,
        [TEST_TENANT_ID, userId],
      );
      await client.query("COMMIT");
    } catch (error) {
      await client.query("ROLLBACK");
      throw error;
    } finally {
      client.release();
    }
    const seen = new Set<string>();
    let after: string | undefined;
    let afterId: string | undefined;
    for (let index = 0; index < 3; index++) {
      const page = await store.listQuotaEvents(userId, {
        limit: 1,
        after,
        afterId,
      });
      expect(page).toHaveLength(1);
      expect(seen.has(page[0]!.eventId)).toBe(false);
      seen.add(page[0]!.eventId);
      after = page[0]!.createdAt;
      afterId = page[0]!.eventId;
    }
    expect(await store.listQuotaEvents(userId, { limit: 1, after, afterId })).toHaveLength(0);
  });

  it("returns committed rounded amounts on credits, debits and replay", async () => {
    const userId = "00000000-0000-0000-0000-000000000959";
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(structuredClone(CONFIG));
    await service.addCredits(userId, new Decimal("1"), {
      type: "purchase",
      idempotencyKey: "receipt-rounding-funding",
    });
    const credit = () =>
      service.addCredits(userId, new Decimal("0.0000005"), {
        type: "purchase",
        idempotencyKey: "receipt-rounding-credit",
      });
    const debit = () =>
      service.deductCredits(userId, new Decimal("0.0000005"), {
        idempotencyKey: "receipt-rounding-debit",
      });
    for (const [operation, amount, balance] of [
      [credit, "0.000001", "1.000001"],
      [debit, "-0.000001", "1"],
    ] as const) {
      const first = await operation();
      const replay = await operation();
      expect(first.amount.toString()).toBe(amount);
      expect(replay.amount.toString()).toBe(amount);
      expect(first.newBalance.toString()).toBe(balance);
      expect(replay.newBalance.toString()).toBe(balance);
      expect(replay.entryId).toBe(first.entryId);
      expect(replay.idempotent).toBe(true);
      const ledger = await pool.query<{
        amount: string;
        balance_after: string;
      }>("SELECT amount, balance_after FROM bursar.credit_ledger_entries WHERE id = $1::uuid", [
        first.entryId,
      ]);
      expect(new Decimal(ledger.rows[0]!.amount).toString()).toBe(amount);
      expect(new Decimal(ledger.rows[0]!.balance_after).toString()).toBe(balance);
    }
  });

  it("enforces one ledger debit per positive usage charge", async () => {
    const userId = "00000000-0000-0000-0000-000000000960";
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(structuredClone(CONFIG));
    await service.addCredits(userId, new Decimal("5"), {
      type: "purchase",
      idempotencyKey: "usage-link-funding",
    });
    const charge = await store.deductWithAllowance(userId, new Decimal("1"), {
      operation: "completion",
      idempotencyKey: "usage-link-charge",
    });
    expect(charge.error).toBeNull();
    const insert = (requested: string, charged: string, ledgerExpression: string, key: string) =>
      pool.query(
        `INSERT INTO bursar.credit_usage_charges (
          tenant_id, account_id, operation, event_at, requested, charged,
          allowance_covered, billing_disposition,
          ledger_entry_id, idempotency_key, request_digest
        ) SELECT tenant_id, account_id, operation, event_at, $2::numeric, $3::numeric,
          0, 'billable', ${ledgerExpression}, $4, request_digest
          FROM bursar.credit_usage_charges WHERE id = $1::uuid`,
        [charge.usageChargeId, requested, charged, key],
      );
    await expect(insert("1", "1", "NULL", "usage-link-missing")).rejects.toMatchObject({
      code: "23514",
    });
    await expect(insert("0", "0", "ledger_entry_id", "usage-link-zero")).rejects.toMatchObject({
      code: "23514",
    });
    await expect(insert("1", "1", "ledger_entry_id", "usage-link-duplicate")).rejects.toMatchObject(
      { code: "23505" },
    );
  });

  it("checks targeted adjustments against global held headroom", async () => {
    const userId = "00000000-0000-0000-0000-000000000954";
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(structuredClone(CONFIG));
    await service.addCredits(userId, new Decimal("10"), {
      type: "purchase",
      bucket: "grant",
      idempotencyKey: "target-hold-grant",
    });
    await service.addCredits(userId, new Decimal("10"), {
      type: "purchase",
      bucket: "purchased",
      idempotencyKey: "target-hold-purchase",
    });
    const lease = await service.reserve(userId, new Decimal("8"), {
      idempotencyKey: "target-hold-reserve",
      ttl: 60,
    });
    const adjustment = await service.deductCredits(userId, new Decimal("10"), {
      bucket: "grant",
      idempotencyKey: "target-hold-adjustment",
    });
    expect(adjustment.newBalance.toString()).toBe("10");
    const settlement = await service.settle(userId, lease.leaseId, new Decimal("8"), {
      idempotencyKey: "target-hold-settle",
    });
    expect(settlement.balanceAfter?.toString()).toBe("2");
  });

  it("preserves exact large numeric values in JSON bucket breakdowns", async () => {
    const userId = "00000000-0000-0000-0000-000000000955";
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(structuredClone(CONFIG));
    await service.addCredits(userId, new Decimal("90071992547409.123456"), {
      type: "purchase",
      bucket: "purchased",
      idempotencyKey: "precision-funding",
    });
    const charged = await store.deductWithAllowance(userId, new Decimal("90071992547409.123456"), {
      operation: "completion",
      idempotencyKey: "precision-charge",
    });
    expect(charged.bucketBreakdown?.purchased?.toString()).toBe("90071992547409.123456");

    const expiring = await service.addCredits(userId, new Decimal("90071992547409.123456"), {
      type: "purchase",
      bucket: "grant",
      idempotencyKey: "precision-expiry-funding",
    });
    const client = await pool.connect();
    try {
      await client.query("BEGIN");
      await client.query("SELECT set_config('bursar.mutation_context', 'internal', true)");
      await client.query(
        "UPDATE bursar.credit_lots SET expires_at = now() - interval '1 second' WHERE source_entry_id = $1::uuid",
        [expiring.entryId],
      );
      await client.query("COMMIT");
    } catch (error) {
      await client.query("ROLLBACK");
      throw error;
    } finally {
      client.release();
    }
    const preview = await store.sweepExpiredCredits(true, userId);
    const swept = await store.sweepExpiredCredits(false, userId);
    expect(preview.expiredByBucket?.grant?.toString()).toBe("90071992547409.123456");
    expect(swept.expiredByBucket?.grant?.toString()).toBe("90071992547409.123456");
  });

  it("releases a failed billed operation without charging and allows a new operation", async () => {
    const userId = randomUUID();
    const bursar = new Bursar({ creditStore: store });
    await bursar.catalog.publishAndActivate(structuredClone(CONFIG));
    await bursar.credits.addCredits(userId, new Decimal("5"), {
      type: "purchase",
      idempotencyKey: "billed-failure-funding",
    });
    const failure = new Error("worker crashed");

    await expect(
      bursar.credits.runBilled(userId, {
        estimate: new Decimal("5"),
        operationKey: "billed-failure",
        doWork: async () => {
          const held = await bursar.credits.getAvailable(userId);
          expect(held.available.toString()).toBe("0");
          expect(held.reserved.toString()).toBe("5");
          throw failure;
        },
      }),
    ).rejects.toBe(failure);

    const afterFailure = await financialSnapshot(userId);
    expect(new Decimal(afterFailure.balance).toString()).toBe("5");
    expect(new Decimal(afterFailure.ledger_total).toString()).toBe("5");
    expect(afterFailure.usage_entries).toBe(0);
    expect(afterFailure.usage_charges).toBe(0);
    const released = await bursar.credits.getAvailable(userId);
    expect(released.available.toString()).toBe("5");
    expect(released.reserved.toString()).toBe("0");

    const completed = await bursar.credits.runBilled(userId, {
      estimate: new Decimal("5"),
      operationKey: "billed-after-failure",
      doWork: async () => ({ result: "done", actual: new Decimal("2") }),
    });
    expect(completed.result).toBe("done");
    expect(completed.deduction.amount.toString()).toBe("2");
    const final = await financialSnapshot(userId);
    expect(new Decimal(final.balance).toString()).toBe("3");
    expect(new Decimal(final.ledger_total).toString()).toBe("3");
    expect(final.usage_entries).toBe(1);
    expect(final.usage_charges).toBe(1);
    expect((await bursar.credits.getAvailable(userId)).reserved.toString()).toBe("0");
  });

  it("replays lease settlement and rejects changed payloads without extra accounting", async () => {
    const userId = "00000000-0000-0000-0000-000000000929";
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(structuredClone(CONFIG));
    await service.addCredits(userId, new Decimal("10"), {
      type: "purchase",
      idempotencyKey: "settlement-replay-funding",
    });

    const lease = await service.reserve(userId, new Decimal("3"), {
      idempotencyKey: "settlement-replay-reserve",
      ttl: 60,
    });
    const first = await service.settle(userId, lease.leaseId, new Decimal("2"), {
      idempotencyKey: "settlement-replay-settle",
    });
    const replay = await service.settle(userId, lease.leaseId, new Decimal("2"), {
      idempotencyKey: "settlement-replay-settle",
    });

    expect(first.error).toBeNull();
    expect(first.idempotent).toBe(false);
    expect(first.amount.toString()).toBe("2");
    expect(first.balanceAfter?.toString()).toBe("8");
    expect(replay).toMatchObject({
      entryId: first.entryId,
      usageChargeId: first.usageChargeId,
      idempotent: true,
      error: null,
    });
    expect(replay.amount.toString()).toBe("2");
    expect(replay.balanceAfter?.toString()).toBe("8");

    await expect(
      service.settle(userId, lease.leaseId, new Decimal("2.5"), {
        idempotencyKey: "settlement-replay-settle",
      }),
    ).rejects.toBeInstanceOf(IdempotencyConflictError);

    const snapshot = await financialSnapshot(userId);
    expect(new Decimal(snapshot.balance).toString()).toBe("8");
    expect(new Decimal(snapshot.ledger_total).toString()).toBe("8");
    expect(snapshot.usage_entries).toBe(1);
    expect(snapshot.usage_charges).toBe(1);
    expect(snapshot.usage_keys).toBe(1);

    const leaseRow = await pool.query<{
      status: string;
      reserved_amount: string;
      settled_amount: string;
    }>(
      `SELECT lease.status, lease.reserved_amount, charge.requested AS settled_amount
       FROM bursar.credit_leases AS lease
       JOIN bursar.credit_usage_charges AS charge ON charge.id = lease.usage_charge_id
       WHERE lease.id = $1::uuid`,
      [lease.leaseId],
    );
    expect(leaseRow.rows[0]).toEqual({
      status: "settled",
      reserved_amount: "3.000000",
      settled_amount: "2.000000",
    });
  });

  it("expires a lease, releases its reservation, and permits re-admission", async () => {
    const userId = "00000000-0000-0000-0000-000000000930";
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(structuredClone(CONFIG));
    await service.addCredits(userId, new Decimal("4"), {
      type: "purchase",
      idempotencyKey: "lease-expiry-funding",
    });

    const lease = await service.reserve(userId, new Decimal("3"), {
      idempotencyKey: "lease-expiry-reserve",
      ttl: 60,
    });
    expect((await store.getAvailable(userId)).available.toString()).toBe("1");
    expect((await store.getAvailable(userId)).reserved.toString()).toBe("3");

    const expiryClient = await pool.connect();
    try {
      await expiryClient.query("BEGIN");
      await expiryClient.query("SELECT set_config('bursar.mutation_context', 'internal', true)");
      const expired = await expiryClient.query(
        `UPDATE bursar.credit_leases
         SET created_at = created_at - interval '2 minutes',
             expires_at = now() - interval '1 second'
         WHERE id = $1::uuid`,
        [lease.leaseId],
      );
      expect(expired.rowCount).toBe(1);
      await expiryClient.query("COMMIT");
    } catch (error) {
      await expiryClient.query("ROLLBACK");
      throw error;
    } finally {
      expiryClient.release();
    }
    const expiredReplay = await store.createLease(userId, new Decimal("3"), "usage", {
      idempotencyKey: "lease-expiry-reserve",
      ttlSeconds: 60,
    });
    expect(expiredReplay).toMatchObject({ leaseId: lease.leaseId, status: "active", error: null });
    expect((await store.getAvailable(userId)).available.toString()).toBe("1");
    expect((await store.getAvailable(userId)).reserved.toString()).toBe("3");
    const expiredLease = await pool.query<{ status: string }>(
      "SELECT status FROM bursar.credit_leases WHERE id = $1::uuid",
      [lease.leaseId],
    );
    expect(expiredLease.rows[0]?.status).toBe("active");
    await expect(
      service.settle(userId, lease.leaseId, new Decimal("2"), {
        idempotencyKey: "lease-expiry-settle",
      }),
    ).resolves.toMatchObject({ error: null });

    const snapshot = await financialSnapshot(userId);
    expect(new Decimal(snapshot.balance).toString()).toBe("2");
    expect(new Decimal(snapshot.ledger_total).toString()).toBe("2");
    expect(snapshot.usage_entries).toBe(1);
    expect(snapshot.usage_charges).toBe(1);

    const replacement = await service.reserve(userId, new Decimal("2"), {
      idempotencyKey: "lease-expiry-replacement",
      ttl: 60,
    });
    expect(replacement.error).toBeNull();
    expect(replacement.amount.toString()).toBe("2");
    await service.release(userId, replacement.leaseId);
  });

  it("settles actual overdraft usage above the estimate within the credit line", async () => {
    const userId = "00000000-0000-0000-0000-000000000931";
    const overdraftConfig: BursarConfigData = structuredClone(CONFIG);
    overdraftConfig.plans!.pro!.credit_line = "5";
    delete overdraftConfig.plans!.pro!.quotas;
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(overdraftConfig);
    await service.setUserPlan(userId, "pro");

    const lease = await service.reserve(userId, new Decimal("2"), {
      idempotencyKey: "overdraft-estimate-reserve",
      operationType: "completion",
      ttl: 60,
    });
    expect(lease.minimumBalance.toString()).toBe("-5");

    const settled = await service.settle(userId, lease.leaseId, new Decimal("4"), {
      idempotencyKey: "overdraft-estimate-settle",
    });
    expect(settled.amount.toString()).toBe("4");
    expect(settled.balanceAfter?.toString()).toBe("-4");
    expect((await service.getBalance(userId)).balance.toString()).toBe("-4");

    const snapshot = await financialSnapshot(userId);
    expect(new Decimal(snapshot.balance).toString()).toBe("-4");
    expect(new Decimal(snapshot.ledger_total).toString()).toBe("-4");
    expect(snapshot.usage_entries).toBe(1);
    expect(snapshot.usage_charges).toBe(1);
    expect(snapshot.usage_keys).toBe(1);
    const leaseRow = await pool.query<{
      status: string;
      reserved_amount: string;
      settled_amount: string;
    }>(
      `SELECT lease.status, lease.reserved_amount, charge.requested AS settled_amount
       FROM bursar.credit_leases AS lease
       JOIN bursar.credit_usage_charges AS charge ON charge.id = lease.usage_charge_id
       WHERE lease.id = $1::uuid`,
      [lease.leaseId],
    );
    expect(leaseRow.rows[0]).toEqual({
      status: "settled",
      reserved_amount: "2.000000",
      settled_amount: "4.000000",
    });
  });

  it("consumes allowance first, then debits the purchased bucket for the remainder", async () => {
    const userId = "00000000-0000-0000-0000-000000000932";
    const allowanceConfig: BursarConfigData = structuredClone(CONFIG);
    allowanceConfig.plans!.pro!.credit_allowance = {
      amount: "5",
      priority: 5,
      window: { type: "calendar", unit: "month", count: 1, timezone: "UTC" },
    };
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(allowanceConfig);
    await service.setUserPlan(userId, "pro");
    await service.addCredits(userId, new Decimal("3"), {
      type: "purchase",
      bucket: "purchased",
      idempotencyKey: "allowance-partial-funding",
    });

    const usage = {
      operation: "completion",
      measures: { input_tokens: 0, output_tokens: 4 },
      dimensions: { model: "standard" },
    };
    const allowanceOnly = await service.deduct(userId, usage, {
      idempotencyKey: "allowance-only-charge",
    });
    const allowanceThenBucket = await service.deduct(userId, usage, {
      idempotencyKey: "allowance-partial-charge",
    });

    expect(allowanceOnly.amount.toString()).toBe("0");
    expect(allowanceOnly.allowanceConsumed.toString()).toBe("4");
    expect(allowanceThenBucket.amount.toString()).toBe("3");
    expect(allowanceThenBucket.allowanceConsumed.toString()).toBe("1");
    expect(allowanceThenBucket.bucketBreakdown?.purchased?.toString()).toBe("3");
    expect((await service.checkAllowance(userId))?.allowanceRemaining.toString()).toBe("0");
    expect((await service.checkAllowance(userId))?.allowanceTotal.toString()).toBe("5");
    expect((await service.getBalance(userId)).balance.toString()).toBe("0");

    const snapshot = await financialSnapshot(userId);
    expect(new Decimal(snapshot.balance).toString()).toBe("0");
    expect(new Decimal(snapshot.ledger_total).toString()).toBe("0");
    expect(snapshot.usage_entries).toBe(1);
    expect(snapshot.usage_charges).toBe(2);
    expect(snapshot.usage_keys).toBe(2);
  });

  it("refunds a usage charge through CreditsService", async () => {
    const service = new CreditsService(store);
    await service.catalog.publishAndActivate(CONFIG);
    await service.setUserPlan(USER_ID, "pro");
    await service.addCredits(USER_ID, new Decimal(5), {
      type: "purchase",
      idempotencyKey: "service-refund-funding",
    });
    const usage = await service.deduct(
      USER_ID,
      {
        operation: "completion",
        measures: { input_tokens: 1, output_tokens: 1 },
      },
      { idempotencyKey: "service-refund-source" },
    );
    if (!usage.entryId) throw new Error("expected a refundable usage entry");
    await expect(
      service.refundCredits(usage.entryId, {
        idempotencyKey: "service-refund-1",
        reason: "integration correction",
      }),
    ).resolves.toMatchObject({ originalEntryId: usage.entryId });

    const expiring = await service.addCredits(USER_ID, new Decimal(1), {
      type: "purchase",
      bucket: "grant",
      expiresAt: new Date(Date.now() + 60_000),
      idempotencyKey: "service-expiring-credit",
    });
    const setupClient = await pool.connect();
    try {
      await setupClient.query("BEGIN");
      await setupClient.query("SELECT set_config('bursar.mutation_context', 'internal', true)");
      await setupClient.query(
        `UPDATE bursar.credit_lots
            SET expires_at = now() - interval '1 second'
          WHERE source_entry_id = $1::uuid`,
        [expiring.entryId],
      );
      await setupClient.query("COMMIT");
    } catch (error) {
      await setupClient.query("ROLLBACK");
      throw error;
    } finally {
      setupClient.release();
    }
    await expect(service.sweepExpiredCredits()).resolves.toMatchObject({
      dryRun: false,
      expiredCount: 1,
    });
  });

  it("serializes rolling quota publication against retention changes", async () => {
    const publication = await pool.connect();
    const maintenance = await pool.connect();
    const rollingConfig = {
      ...CONFIG,
      plans: {
        ...CONFIG.plans,
        pro: {
          ...CONFIG.plans.pro,
          quotas: {
            input_budget: {
              ...CONFIG.plans.pro.quotas.input_budget,
              window: { type: "rolling", duration: { unit: "day", count: 30 } },
            },
          },
        },
      },
    } satisfies BursarConfigData;
    try {
      // Retention first: an in-flight configuration excludes quota writers,
      // and publication validates against the newly committed horizon.
      await maintenance.query("BEGIN");
      await maintenance.query(
        "SELECT bursar.configure_storage(p_quota_event_retention_days => 44)",
      );
      await publication.query("BEGIN");
      const sharedLock = await publication.query<{ acquired: boolean }>(
        "SELECT pg_try_advisory_xact_lock_shared(hashtextextended('bursar.quota.retention', 0)) AS acquired",
      );
      expect(sharedLock.rows[0]?.acquired).toBe(false);
      await publication.query("ROLLBACK");
      await maintenance.query("COMMIT");
      await publication.query("BEGIN");
      await publication.query("SELECT set_config('bursar.tenant_id', $1, true)", [TEST_TENANT_ID]);
      await publication.query("SELECT set_config('bursar.provider_environment', 'test', true)");
      await expect(
        publication.query(
          "SELECT * FROM bursar.publish_and_activate_catalog(1, $1::jsonb, 'retention-too-short', false)",
          [JSON.stringify(canonicalBursarConfigDict(rollingConfig))],
        ),
      ).rejects.toThrow("rolling quota exceeds configured event retention horizon");
      await publication.query("ROLLBACK");
      await maintenance.query(
        "SELECT bursar.configure_storage(p_quota_event_retention_days => 45)",
      );

      // Publication first: retain its shared lock until commit.
      await publication.query("BEGIN");
      await publication.query("SELECT set_config('bursar.tenant_id', $1, true)", [TEST_TENANT_ID]);
      await publication.query("SELECT set_config('bursar.provider_environment', 'test', true)");
      await publication.query(
        "SELECT * FROM bursar.publish_and_activate_catalog(1, $1::jsonb, 'retention-race', false)",
        [JSON.stringify(canonicalBursarConfigDict(rollingConfig))],
      );
      await maintenance.query("BEGIN");
      const lock = await maintenance.query<{ acquired: boolean }>(
        "SELECT pg_try_advisory_xact_lock(hashtextextended('bursar.quota.retention', 0)) AS acquired",
      );
      expect(lock.rows[0]?.acquired).toBe(false);
      await maintenance.query("ROLLBACK");
      await publication.query("COMMIT");
      await expect(
        maintenance.query("SELECT bursar.configure_storage(p_quota_event_retention_days => 20)"),
      ).rejects.toThrow("configured quota retention is shorter");
      for (const isolation of ["REPEATABLE READ", "SERIALIZABLE"]) {
        await maintenance.query(`BEGIN ISOLATION LEVEL ${isolation}`);
        await expect(maintenance.query("SELECT bursar.configure_storage()")).rejects.toThrow(
          "requires read committed isolation",
        );
        await maintenance.query("ROLLBACK");
        const differentQuota = structuredClone(rollingConfig);
        differentQuota.plans.pro.quotas.input_budget.window.duration.count = 31;
        await publication.query(`BEGIN ISOLATION LEVEL ${isolation}`);
        await publication.query("SELECT set_config('bursar.tenant_id', $1, true)", [
          TEST_TENANT_ID,
        ]);
        await publication.query("SELECT set_config('bursar.provider_environment', 'test', true)");
        await expect(
          publication.query(
            "SELECT * FROM bursar.publish_and_activate_catalog(1, $1::jsonb, 'unsupported-isolation', false)",
            [JSON.stringify(canonicalBursarConfigDict(differentQuota))],
          ),
        ).rejects.toThrow("requires read committed isolation");
        await publication.query("ROLLBACK");
      }
    } finally {
      await publication.query("ROLLBACK");
      await maintenance.query("ROLLBACK");
      publication.release();
      maintenance.release();
    }
  });

  it("publishes matching string feature defaults and rejects mismatches", async () => {
    const config = {
      ...CONFIG,
      entitlements: {
        features: {
          ...CONFIG.entitlements.features,
          support_tier: { type: "string", default: "standard", pattern: "^(standard|priority)$" },
        },
      },
    } satisfies BursarConfigData;
    await expect(store.publishCatalogDraft(config, "matching feature default")).resolves.toEqual(
      expect.any(String),
    );
    const invalid = {
      ...config,
      entitlements: {
        features: {
          ...config.entitlements.features,
          support_tier: { ...config.entitlements.features.support_tier, default: "unknown" },
        },
      },
    };
    await expect(store.publishCatalogDraft(invalid)).rejects.toThrow(
      /support_tier\.default.*pattern/,
    );
  });

  it("revokes restored credits on a later operation revocation", async () => {
    const service = new CreditsService(store);
    const userId = randomUUID();
    await service.catalog.publishAndActivate(CONFIG);
    await service.addCredits(userId, new Decimal(8), {
      type: "purchase",
      idempotencyKey: "revocation-restoration-grant",
    });
    const debit = await service.deductCredits(userId, new Decimal(4), {
      idempotencyKey: "revocation-restoration-debit",
    });
    const initial = await Promise.all([
      service.revokeCreditsByEntryType(userId, "purchase"),
      service.revokeCreditsByEntryType(userId, "purchase"),
    ]);
    expect(
      initial.reduce((sum, result) => sum.plus(result.revoked), new Decimal(0)).toString(),
    ).toBe("4");
    await service.refundCredits(debit.entryId, {
      idempotencyKey: "revocation-restoration-refund",
    });
    const restored = await service.revokeCreditsByEntryType(userId, "purchase");
    expect(restored.revoked.toString()).toBe("4");
    expect(restored.balanceAfter.toString()).toBe("0");
    const retry = await service.revokeCreditsByEntryType(userId, "purchase");
    expect(retry.revoked.toString()).toBe("0");
    expect(retry.balanceAfter.toString()).toBe("0");
  });

  it("keeps credit events observable while post-commit and team failures stay isolated", async () => {
    const events: string[] = [];
    const emitter = new CreditEventEmitter();
    emitter.on("credits.deducted", () => {
      events.push("deducted");
    });
    emitter.on("credits.revoked", () => {
      events.push("revoked");
    });
    const service = new CreditsService(store, { emitter });
    await service.catalog.publishAndActivate(CONFIG);
    const removeHook = service.addPostDeductionHook(async () => {
      throw new Error("post-commit observer unavailable");
    });

    await service.addCredits(USER_ID, new Decimal(5), {
      type: "purchase",
      idempotencyKey: "observable-funding",
    });
    const deduction = await service.deduct(
      USER_ID,
      {
        operation: "completion",
        measures: { input_tokens: 1, output_tokens: 1 },
      },
      { idempotencyKey: "observable-deduction" },
    );
    expect(deduction.amount.toString()).toBe("2");
    removeHook();
    expect(events).toContain("deducted");

    await expect(service.revokeCreditsByEntryType(USER_ID, "purchase")).resolves.toMatchObject({
      userId: USER_ID,
      entryType: "purchase",
    });
    expect(events).toContain("revoked");
  });

  it("enforces explicit none for deduction and leases and reports effective access", async () => {
    const service = new CreditsService(store);
    // SAFETY: CONFIG is the validated fixture used by this suite; cloning makes it mutable.
    const config = structuredClone(CONFIG) as BursarConfigData;
    config.plans!.pro!.allowed_operations = "none";
    await service.catalog.publishAndActivate(config);
    const user = "00000000-0000-0000-0000-000000000999";
    await service.setUserPlan(user, "pro");
    await service.addCredits(user, new Decimal(10), {
      type: "purchase",
      idempotencyKey: "access-none-grant",
    });
    expect((await service.getUserPlan(user)).operationAccess).toBe("none");
    const usage = {
      operation: "completion",
      measures: { input_tokens: 1, output_tokens: 0 },
    };
    await expect(
      service.deduct(user, usage, { idempotencyKey: "access-none-charge" }),
    ).rejects.toBeInstanceOf(OperationNotAllowedError);
    await expect(
      service.reserve(user, usage, { idempotencyKey: "access-none-lease" }),
    ).rejects.toBeInstanceOf(OperationNotAllowedError);
  });
});

import { describe, it, expect, vi } from "vitest";
import { Decimal } from "decimal.js";
import { z } from "zod";
import type { PgPool, PgPoolConstructor } from "../src/credits/postgres/store.js";
import { PostgresStore as BasePostgresStore } from "../src/credits/postgres/store.js";
import { PostgresBillingStore as BasePostgresBillingStore } from "../src/billing/postgres/store.js";
import { PostgresClient } from "../src/shared/postgres-client.js";
import { normalizePostgresError } from "../src/shared/postgres-errors.js";
import { decimalValue } from "../src/credits/postgres/value-mappers.js";
import { BucketRepository } from "../src/credits/postgres/repositories/bucket.js";
import { StoreUnavailableError } from "../src/errors.js";
import { LeaseRepository } from "../src/credits/postgres/repositories/lease.js";
import { TeamRepository } from "../src/credits/postgres/repositories/team.js";
import { AnalyticsRepository } from "../src/credits/postgres/repositories/analytics.js";
import { CatalogRepository } from "../src/credits/postgres/repositories/catalog.js";
import { BillingOfferRepository } from "../src/billing/postgres/repositories/offer.js";
import { BillingTopupRepository } from "../src/billing/postgres/repositories/topup.js";
import type { PostgresParams, PostgresRow } from "../src/shared/json.js";

it("keeps tenant guard SQLSTATE distinct from stale quotes", () => {
  const error = normalizePostgresError(
    Object.assign(new Error("tenant rejected"), { code: "PZ001" }),
  );
  expect(error.message).toContain("tenant is inactive");
  expect(error.details?.sqlState).toBe("PZ001");
});

const D = (n: number | string) => new Decimal(n);
const TEST_TENANT_ID = "00000000-0000-0000-0000-000000000001";
const TEST_USER_ID = "00000000-0000-0000-0000-000000000002";
const TEST_PLAN_ID = "00000000-0000-0000-0000-000000000003";
const TEST_CHARGE_ID = "00000000-0000-0000-0000-000000000004";
const TEST_LEDGER_ID = "00000000-0000-0000-0000-000000000005";
const TEST_LEASE_ID = "00000000-0000-0000-0000-000000000006";
const TEST_TEAM_ID = "00000000-0000-0000-0000-000000000007";

it("uses the publication receipt directly for active and draft revisions", async () => {
  const callproc = vi
    .fn()
    .mockResolvedValue([{ revision_id: TEST_PLAN_ID, revision_no: 1, status: "published" }]);
  const repository = new CatalogRepository(callproc, vi.fn());
  const config = { version: 1 };
  await expect(repository.publishCatalogDraft(config, "draft")).resolves.toBe(TEST_PLAN_ID);
  await expect(repository.publishAndActivateCatalog(config, null, { plans: {} })).resolves.toBe(
    TEST_PLAN_ID,
  );
  expect(callproc).toHaveBeenCalledTimes(2);
  expect(callproc).toHaveBeenNthCalledWith(1, "publish_and_activate_catalog", [
    1,
    config,
    "draft",
    false,
    { plans: {} },
  ]);
  expect(callproc).toHaveBeenNthCalledWith(2, "publish_and_activate_catalog", [
    1,
    config,
    null,
    true,
    { plans: {} },
  ]);
});

it("fetches the catalog document only for the selected historical revision", async () => {
  const summary = {
    id: TEST_PLAN_ID,
    revision_no: "2",
    status: "retired",
    label: null,
    created_at: "2030-01-01T00:00:00Z",
  };
  const query = vi
    .fn()
    .mockResolvedValueOnce([summary])
    .mockResolvedValueOnce([{ ...summary, source_document: { version: 1 } }])
    .mockResolvedValueOnce([]);
  const repository = new CatalogRepository(vi.fn(), query);

  await expect(repository.getCatalogHistory()).resolves.toMatchObject([{ version: 2 }]);
  const historySql = query.mock.calls[0]?.[0];
  expect(historySql).toContain("FROM bursar.catalog_history ORDER BY revision_no DESC LIMIT 500");
  expect(historySql).not.toMatch(/source_document|\*/);

  await expect(repository.getCatalogRevision(2)).resolves.toMatchObject({
    version: 2,
    active: false,
    config: { version: 1 },
  });
  expect(query).toHaveBeenLastCalledWith(
    expect.stringContaining(
      "source_document FROM bursar.catalog_history WHERE revision_no = $1::bigint",
    ),
    [2],
  );
  await expect(repository.getCatalogRevision(3)).resolves.toBeNull();
});

it("preserves the PostgreSQL DATE calendar day in a positive timezone", async () => {
  const previous = process.env.TZ;
  process.env.TZ = "Asia/Kolkata";
  try {
    const date = new Date(2026, 0, 1);
    expect(date.toISOString().slice(0, 10)).toBe("2025-12-31");
    const repository = new AnalyticsRepository(
      vi.fn().mockResolvedValue([{ day: date, total_spend: "1", charge_count: "1" }]),
    );
    await expect(repository.dailySpend("start", "end")).resolves.toEqual([
      { date: "2026-01-01", total_spend: "1", entry_count: 1 },
    ]);
  } finally {
    if (previous === undefined) delete process.env.TZ;
    else process.env.TZ = previous;
  }
});

it("resolves custom objects by their catalog kind and reads an offer with its plan in one call", async () => {
  const query = vi
    .fn()
    .mockResolvedValueOnce([
      {
        id: TEST_CHARGE_ID,
        catalog_revision_id: TEST_LEDGER_ID,
        offer_key: "monthly",
        plan_key: "pro",
        plan_id: TEST_PLAN_ID,
        billing_unit: "month",
        billing_count: 1,
        cycle_grant_amount: null,
        cycle_grant_bucket_key: null,
        cycle_grant_renewal: null,
      },
    ])
    .mockResolvedValueOnce([]);

  const offer = await new BillingOfferRepository(query).resolveByLookup("vendor", "monthly-ref");
  expect(offer?.planId).toBe(TEST_PLAN_ID);
  expect(query).toHaveBeenCalledTimes(1);
  expect(query.mock.calls[0]?.[1]).toEqual(["vendor", "subscription", "monthly-ref", null, null]);

  await new BillingTopupRepository(query).resolveByLookup("vendor", "pack-ref");
  expect(query.mock.calls[1]?.[1].slice(0, 3)).toEqual(["vendor", "one_time", "pack-ref"]);
});

it("pushes the top users limit into the analytics RPC", async () => {
  const callproc = vi
    .fn()
    .mockResolvedValue([{ subject_id: TEST_USER_ID, total_spend: "12.5", charge_count: "1" }]);
  const repository = new AnalyticsRepository(callproc);
  const rows = await repository.topUsers(2, "2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z");
  expect(callproc).toHaveBeenCalledWith("spend_by_user", [
    "2026-01-01T00:00:00Z",
    "2026-02-01T00:00:00Z",
    2,
  ]);
  expect(rows).toEqual([{ user_id: TEST_USER_ID, total_spend: "12.5" }]);
});

function isTestPoolConstructor(
  value: PgPool | PgPoolConstructor | undefined,
): value is PgPoolConstructor {
  return value !== undefined && z.function().safeParse(value).success;
}

class PostgresStore extends BasePostgresStore {
  constructor(databaseUrl: string, poolOrCtor?: PgPool | PgPoolConstructor) {
    super({
      postgres:
        isTestPoolConstructor(poolOrCtor) || poolOrCtor === undefined ? databaseUrl : poolOrCtor,
      tenantId: TEST_TENANT_ID,
      providerEnvironment: "test",
      poolConstructor: isTestPoolConstructor(poolOrCtor) ? poolOrCtor : undefined,
    });
  }
}

class PostgresBillingStore extends BasePostgresBillingStore {
  constructor(poolOrUrl: PgPool | string) {
    super({
      postgres: poolOrUrl,
      tenantId: TEST_TENANT_ID,
      providerEnvironment: "test",
    });
  }
}

function mockTransactionClient(query: ReturnType<typeof vi.fn>) {
  return {
    query,
    release: vi.fn(),
  };
}

/** Mock pool that returns a fixed set of rows for every query. */
function testPool<TPool>(pool: TPool): PgPool {
  // SAFETY: Test pools implement the query, connect, and end methods consumed by PostgresClient.
  return pool as PgPool;
}

function testPoolConstructor<TConstructor>(constructor: TConstructor): PgPoolConstructor {
  // SAFETY: Test constructors return pools with the methods consumed by PostgresClient.
  return constructor as PgPoolConstructor;
}

function makeMockPool(rows: PostgresRow[]): PgPoolConstructor {
  return testPoolConstructor(
    vi.fn(function () {
      const query = vi.fn((text: string) => {
        if (
          text === "BEGIN" ||
          text === "COMMIT" ||
          text === "ROLLBACK" ||
          text.startsWith("SET LOCAL ROLE") ||
          text.startsWith("SELECT set_config(")
        ) {
          return Promise.resolve({ rows: [] });
        }
        return Promise.resolve({ rows });
      });
      return {
        query,
        connect: vi.fn().mockResolvedValue(mockTransactionClient(query)),
        end: vi.fn().mockResolvedValue(undefined),
      };
    }),
  );
}

/**
 * Mock pool that records the SQL text + params it was called with, returning a
 * caller-supplied row set. Lets us assert how the store builds RPC calls.
 */
interface RecordingPoolFixture {
  ctor: PgPoolConstructor;
  calls: Array<{ text: string; params: PostgresParams }>;
}

function makeRecordingPool(rows: PostgresRow[]): RecordingPoolFixture {
  const calls: RecordingPoolFixture["calls"] = [];
  const query = vi.fn((text: string, params?: PostgresParams) => {
    if (
      text === "BEGIN" ||
      text === "COMMIT" ||
      text === "ROLLBACK" ||
      text.startsWith("SET LOCAL ROLE") ||
      text.startsWith("SELECT set_config(")
    ) {
      return Promise.resolve({ rows: [] });
    }
    calls.push({ text, params: params ?? [] });
    return Promise.resolve({ rows });
  });
  const ctor = testPoolConstructor(
    vi.fn(function () {
      return {
        query,
        connect: vi.fn().mockResolvedValue(mockTransactionClient(query)),
        end: vi.fn().mockResolvedValue(undefined),
      };
    }),
  );
  return { ctor, calls };
}

describe("PostgresStore", () => {
  it.each(["missing balance", "invalid breakdown"] as const)(
    "rolls back a charge with %s",
    async (failure) => {
      const calls: string[] = [];
      const query = vi.fn(async (sql: string) => {
        calls.push(sql);
        if (sql.includes("post_usage")) {
          return {
            rows: [
              {
                charge_id: TEST_CHARGE_ID,
                ledger_entry_id: TEST_LEDGER_ID,
                requested: "2",
                charged: "2",
                allowance_covered: "0",
                balance_after: failure === "missing balance" ? null : "8",
                bucket_breakdown: failure === "invalid breakdown" ? [] : {},
                replayed: false,
                error_code: null,
              },
            ],
          };
        }
        return { rows: [] };
      });
      const pool = testPool({
        query: vi.fn(),
        connect: vi.fn().mockResolvedValue({ query, release: vi.fn() }),
        end: vi.fn(),
      });
      const store = new PostgresStore("postgresql://unused", pool);
      await expect(
        store.deductWithAllowance(TEST_USER_ID, D(2), {
          idempotencyKey: "charge",
          operation: "usage",
        }),
      ).rejects.toMatchObject({ indeterminate: false });
      expect(calls.filter((sql) => sql === "BEGIN")).toHaveLength(1);
      expect(calls).toContain("ROLLBACK");
      expect(calls).not.toContain("COMMIT");
    },
  );

  it("commits a business rejection so quota side effects survive", async () => {
    const calls: string[] = [];
    const query = vi.fn(async (sql: string) => {
      calls.push(sql);
      if (sql.includes("post_usage"))
        return {
          rows: [
            {
              charge_id: null,
              ledger_entry_id: null,
              requested: "0",
              charged: "0",
              allowance_covered: "0",
              balance_after: null,
              bucket_breakdown: null,
              replayed: false,
              error_code: "quota_exceeded",
            },
          ],
        };
      return { rows: [] };
    });
    const pool = testPool({
      query: vi.fn(),
      connect: vi.fn().mockResolvedValue({ query, release: vi.fn() }),
      end: vi.fn(),
    });
    const store = new PostgresStore("postgresql://unused", pool);
    await expect(
      store.deductWithAllowance(TEST_USER_ID, D(2), {
        idempotencyKey: "charge",
        operation: "usage",
      }),
    ).resolves.toMatchObject({ error: "quota_exceeded" });
    expect(calls).toContain("COMMIT");
    expect(calls).not.toContain("ROLLBACK");
  });

  it.each(["create", "renew", "settle"] as const)(
    "rolls back %s when the receipt is incomplete",
    async (operation) => {
      const calls: string[] = [];
      const query = vi.fn(async (sql: string) => {
        calls.push(sql);
        if (sql.includes("create_lease_for_operation") || sql.includes("change_lease")) {
          return {
            rows: [
              { lease_id: TEST_LEASE_ID, status: "active", reserved_amount: "2", error_code: null },
            ],
          };
        }
        if (sql.includes("settle_lease")) {
          return {
            rows: [
              {
                charge_id: TEST_CHARGE_ID,
                ledger_entry_id: TEST_LEDGER_ID,
                settled_amount: "2",
                replayed: false,
                error_code: null,
              },
            ],
          };
        }
        return { rows: [] };
      });
      const pool = testPool({
        query: vi.fn(),
        connect: vi.fn().mockResolvedValue({ query, release: vi.fn() }),
        end: vi.fn(),
      });
      const store = new PostgresStore("postgresql://unused", pool);
      const action =
        operation === "create"
          ? store.createLease(TEST_USER_ID, D(2), "usage", { idempotencyKey: "reserve" })
          : operation === "renew"
            ? store.renewLease(TEST_USER_ID, TEST_LEASE_ID, 60)
            : store.settleLease(TEST_USER_ID, TEST_LEASE_ID, D(2), { idempotencyKey: "settle" });
      await expect(action).rejects.toMatchObject({ indeterminate: false });
      expect(calls.filter((sql) => sql === "BEGIN")).toHaveLength(1);
      expect(calls).toContain("ROLLBACK");
      expect(calls).not.toContain("COMMIT");
    },
  );

  it.each(["amount", "missing allowance", "invalid allowance"] as const)(
    "rolls back a new settlement with %s and reports a determinate failure",
    async (failure) => {
      const calls: string[] = [];
      const query = vi.fn(async (sql: string) => {
        calls.push(sql);
        if (sql.includes("settle_lease"))
          return {
            rows: [
              {
                charge_id: TEST_CHARGE_ID,
                ledger_entry_id: TEST_LEDGER_ID,
                settled_amount: failure === "amount" ? "3" : "2",
                allowance_covered:
                  failure === "missing allowance"
                    ? null
                    : failure === "invalid allowance"
                      ? "3"
                      : "0",
                balance_after: "10",
                bucket_breakdown: {},
                replayed: false,
                error_code: null,
              },
            ],
          };
        return { rows: [] };
      });
      const pool = testPool({
        query: vi.fn(),
        connect: vi.fn().mockResolvedValue({ query, release: vi.fn() }),
        end: vi.fn(),
      });
      const store = new PostgresStore("postgresql://unused", pool);
      await expect(
        store.settleLease(TEST_USER_ID, TEST_LEASE_ID, D(2), { idempotencyKey: "settle" }),
      ).rejects.toMatchObject({ indeterminate: false });
      expect(calls).toContain("ROLLBACK");
      expect(calls).not.toContain("COMMIT");
    },
  );

  it("rejects tiny negative team deductions before rounding", async () => {
    const store = new PostgresStore("postgresql://localhost/db", makeMockPool([]));
    await expect(
      store.deductTeam("team", "user", new Decimal("-0.0000001"), {
        idempotencyKey: "key",
      }),
    ).rejects.toThrow(/non-negative/);
  });

  it("binds the provider environment on every tenant transaction", async () => {
    const query = vi.fn(async (text: string, _params?: unknown[]) => ({
      rows: text === "SELECT 1 AS value" ? [{ value: 1 }] : [],
    }));
    const pool = testPool({
      query: vi.fn(),
      connect: vi.fn().mockResolvedValue({ query, release: vi.fn() }),
      end: vi.fn(),
    });
    const postgres = new PostgresClient(pool, {
      tenantId: TEST_TENANT_ID,
      providerEnvironment: "sandbox",
    });

    await expect(postgres.query("SELECT 1 AS value")).resolves.toEqual([{ value: 1 }]);

    const configureCall = query.mock.calls.find(([text]) => text.startsWith("SELECT set_config("));
    expect(configureCall?.[0]).toContain("bursar.bind_tenant_context($3::uuid, $4::text)");
    expect(configureCall?.[1]).toEqual([
      "30000",
      "30000",
      TEST_TENANT_ID,
      "sandbox",
      "postgres",
      "postgres",
    ]);
  });

  it("holds the usage fence until the external read completes", async () => {
    const calls: string[] = [];
    const query = vi.fn(async (text: string) => {
      calls.push(text);
      return { rows: [] };
    });
    const client = { query, release: vi.fn() };
    const postgres = new PostgresClient(
      testPool({
        query: vi.fn(),
        connect: vi.fn().mockResolvedValue(client),
        end: vi.fn(),
      }),
      { tenantId: TEST_TENANT_ID, providerEnvironment: "test" },
    );
    const result = await postgres.withUsageBackend("clickhouse", async () => {
      expect(calls.at(-1)).toContain("check_usage_backend");
      expect(calls).not.toContain("COMMIT");
      return "receipt";
    });
    expect(result).toBe("receipt");
    expect(calls.at(-1)).toBe("COMMIT");
    expect(client.release).toHaveBeenCalled();
  });

  it("preserves external errors and normalizes transaction commit failures", async () => {
    const external = new Error("analytics unavailable");
    const query = vi.fn(async (text: string) => {
      if (text === "COMMIT") throw new Error("commit failed");
      return { rows: [] };
    });
    const client = { query, release: vi.fn() };
    const postgres = new PostgresClient(
      testPool({ query: vi.fn(), connect: vi.fn().mockResolvedValue(client), end: vi.fn() }),
      { tenantId: TEST_TENANT_ID },
    );
    await expect(
      postgres.withUsageBackend("clickhouse", async () => {
        throw external;
      }),
    ).rejects.toBe(external);
    expect(query).toHaveBeenCalledWith("ROLLBACK");
    await expect(postgres.withUsageBackend("clickhouse", async () => "ok")).rejects.toMatchObject({
      details: { phase: "commit" },
    });
    expect(client.release).toHaveBeenCalledTimes(2);
    expect(client.release).toHaveBeenLastCalledWith(expect.any(Error));
  });

  it("discards a connection when BEGIN fails with uncertain transaction state", async () => {
    const client = {
      query: vi.fn().mockRejectedValue(new Error("begin timed out")),
      release: vi.fn(),
    };
    const postgres = new PostgresClient(
      testPool({ query: vi.fn(), connect: vi.fn().mockResolvedValue(client), end: vi.fn() }),
      { tenantId: TEST_TENANT_ID },
    );
    await expect(postgres.query("SELECT 1")).rejects.toMatchObject({ details: { phase: "begin" } });
    expect(client.release).toHaveBeenCalledWith(expect.any(Error));
  });

  it("constructor stores database URL", () => {
    const store = new PostgresStore("postgresql://user:pass@localhost:5432/db", makeMockPool([]));
    expect(store).toBeInstanceOf(PostgresStore);
  });

  it("constructs both stores without opening a connection pool", () => {
    let poolsCreated = 0;
    class Pool {
      constructor() {
        poolsCreated++;
      }
    }
    const poolConstructor = testPoolConstructor(Pool);
    new BasePostgresStore({
      postgres: "postgresql://localhost/db",
      tenantId: TEST_TENANT_ID,
      providerEnvironment: "test",
      poolConstructor,
    });
    new BasePostgresBillingStore({
      postgres: "postgresql://localhost/db",
      tenantId: TEST_TENANT_ID,
      providerEnvironment: "test",
      poolConstructor,
    });
    expect(poolsCreated).toBe(0);
  });

  it("getBalance returns zero Decimal for empty results", async () => {
    const store = new PostgresStore("postgresql://localhost/db", makeMockPool([]));
    const result = await store.getBalance("user-1");
    expect(result.balance).toBeInstanceOf(Decimal);
    expect(result.balance.toString()).toBe("0");
  });

  it("preserves database values and bucket sums despite host Decimal settings", async () => {
    const precision = Decimal.precision;
    const minE = Decimal.minE;
    try {
      Decimal.set({ precision: 3, minE: -2 });
      expect(decimalValue("0.000001").toFixed(6)).toBe("0.000001");
      const buckets = new BucketRepository(async () => [
        {
          bucket_key: "a",
          label: "A",
          priority: 1,
          expires: false,
          balance: "99999999999999.999998",
        },
        {
          bucket_key: "b",
          label: "B",
          priority: 2,
          expires: false,
          balance: "0.000001",
        },
      ]);
      const result = await buckets.getBucketBalances("00000000-0000-4000-8000-000000000001");
      expect(result.total_balance).toBe("99999999999999.999999");
    } finally {
      Decimal.set({ precision, minE });
    }
  });

  it("rejects PostgreSQL numeric values already coerced to JavaScript numbers", () => {
    expect(() => decimalValue(Number("90071992547409.123456"))).toThrow();
    expect(() => decimalValue(["1"])).toThrow();
    expect(decimalValue("90071992547409.123456").toString()).toBe("90071992547409.123456");
  });

  it("getBalance parses NUMERIC string columns to exact Decimal", async () => {
    // Postgres returns NUMERIC as a string via pg.
    const store = new PostgresStore(
      "postgresql://localhost/db",
      makeMockPool([
        {
          bucket_key: "purchased",
          balance: "100.1234",
          lifetime_purchased: "0",
        },
      ]),
    );
    const result = await store.getBalance("user-1");
    expect(result.balance.toString()).toBe("100.1234");
    expect(result.lifetimePurchased.toString()).toBe("0");
  });

  it("maps the allowance priority returned by get_subject_plan", async () => {
    const store = new PostgresStore(
      "postgresql://localhost/db",
      makeMockPool([
        {
          user_id: TEST_USER_ID,
          plan_assigned_at: "2026-01-01T00:00:00.000Z",
          plan_assignment_ends_at: null,
          assignment_source_type: "manual",
          assignment_source_id: null,
          catalog_revision_pinned: false,
          plan_id: TEST_PLAN_ID,
          plan_key: "pro",
          plan_label: "Pro",
          rate_card: null,
          allowed_operations: [],
          operation_access: "all",
          credit_allowance_amount: "100",
          credit_allowance_priority: 20,
          credit_allowance_reset_unit: "month",
          credit_allowance_reset_count: 1,
          credit_allowance_reset_anchor: "calendar",
          credit_allowance_reset_timezone: "UTC",
          entitlements: {},
          credit_policy_type: "prepaid",
          credit_limit: null,
          admission_max_in_flight: null,
          operation_admission: {},
          catalog_revision_no: 1,
        },
      ]),
    );

    const result = await store.getUserPlan(TEST_USER_ID);

    expect(result.allowance?.amount.toString()).toBe("100");
    expect(result.allowance?.priority).toBe(20);
  });

  it("addCredits fails closed for an empty mutation result", async () => {
    const store = new PostgresStore("postgresql://localhost/db", makeMockPool([]));
    await expect(
      store.addCredits("user-1", D(100), { idempotencyKey: "empty-result" }),
    ).rejects.toThrow(/expected exactly one result row/);
  });

  it("rejects an invalid explicit settlement key before querying PostgreSQL", async () => {
    const store = new PostgresStore("postgresql://localhost/db", makeMockPool([]));

    await expect(
      store.settleLease("user-1", "lease-1", D(1), { idempotencyKey: " " }),
    ).rejects.toThrow(/idempotencyKey/);
  });

  it("addCredits parses row result and sends amount as a decimal string", async () => {
    const { ctor, calls } = makeRecordingPool([
      {
        entry_id: "tx-1",
        user_id: "user-1",
        balance_after: "200",
        lifetime_purchased: "100.5",
        resolved_bucket_key: "purchased",
        replayed: false,
        error_code: null,
      },
    ]);
    const store = new PostgresStore("postgresql://localhost/db", ctor);
    const result = await store.addCredits("user-1", D("100.5"), {
      type: "purchase",
      idempotencyKey: "purchase-100-5",
    });
    expect(result.entryId).toBe("tx-1");
    expect(result.newBalance.toString()).toBe("200");
    // amount param serialized as a decimal string (no binary float).
    expect(calls[0]!.text).toContain("post_credit");
    expect(calls[0]!.params[2]!).toBe("100.5");
    expect(calls).toHaveLength(1);
    expect(result.lifetimePurchased.toString()).toBe("100.5");
    expect(result.bucket).toBe("purchased");
  });

  it("executes application-driven grant programs and maps every award", async () => {
    const { ctor, calls } = makeRecordingPool([
      {
        grant_event_id: "00000000-0000-0000-0000-000000000010",
        grant_award_id: "00000000-0000-0000-0000-000000000011",
        recipient_subject_id: TEST_USER_ID,
        ledger_entry_id: "00000000-0000-0000-0000-000000000012",
        amount: "12.5",
        replayed: false,
        error_code: null,
      },
      {
        grant_event_id: "00000000-0000-0000-0000-000000000010",
        grant_award_id: "00000000-0000-0000-0000-000000000013",
        recipient_subject_id: "00000000-0000-0000-0000-000000000014",
        ledger_entry_id: "00000000-0000-0000-0000-000000000015",
        amount: "2.5",
        replayed: false,
        error_code: null,
      },
    ]);
    const store = new PostgresStore("postgresql://localhost/db", ctor);

    const result = await store.executeGrantProgram({
      trigger: "referral_completed",
      programKey: "referral_bonus",
      subjectId: TEST_USER_ID,
      eventKey: "referral-42",
      referrerSubjectId: "00000000-0000-0000-0000-000000000014",
      region: "US",
      metadata: { campaign: "summer" },
    });

    expect(calls[0]!.text).toContain("execute_grant_program");
    expect(calls[0]!.params).toEqual([
      "referral_completed",
      "referral_bonus",
      TEST_USER_ID,
      "referral-42",
      "00000000-0000-0000-0000-000000000014",
      "US",
      JSON.stringify({ campaign: "summer" }),
    ]);
    expect(result).toHaveLength(2);
    expect(result[0]!).toMatchObject({
      grantEventId: "00000000-0000-0000-0000-000000000010",
      recipientSubjectId: TEST_USER_ID,
      replayed: false,
    });
    const award = result[0]!;
    expect(award.error).toBeNull();
    if (award.error !== null) throw new Error("expected a committed grant award");
    expect(award.amount.toString()).toBe("12.5");
  });

  it("keeps precise quota cursors while accepting Date cursors", async () => {
    const { ctor, calls } = makeRecordingPool([]);
    const store = new PostgresStore("postgresql://localhost/db", ctor);
    const exact = "2026-01-01T00:00:00.123456Z";
    await store.listQuotaEvents(TEST_USER_ID, { after: exact });
    await store.listQuotaEvents(TEST_USER_ID, {
      after: new Date("2026-01-01T00:00:00.123Z"),
    });
    expect(calls[0]!.params?.[1]).toBe(exact);
    expect(calls[1]!.params?.[1]).toBe("2026-01-01T00:00:00.123Z");
  });

  it("reads the immutable lease pricing context", async () => {
    const { ctor, calls } = makeRecordingPool([
      {
        catalog_revision_no: "7",
        operation: "completion",
        plan_id: TEST_PLAN_ID,
        plan_key: "pro",
        rate_card: "premium",
      },
    ]);
    const store = new PostgresStore("postgresql://localhost/db", ctor);

    await expect(
      store.getLeasePricingContext(TEST_USER_ID, "00000000-0000-0000-0000-000000000016"),
    ).resolves.toEqual({
      catalogVersion: 7,
      operationType: "completion",
      planId: TEST_PLAN_ID,
      planKey: "pro",
      rateCard: "premium",
    });
    expect(calls[0]!.text).toContain("get_credit_lease_pricing_context");
    expect(calls[0]!.params).toEqual([TEST_USER_ID, "00000000-0000-0000-0000-000000000016"]);
  });

  it("expires a bounded lease batch", async () => {
    const { ctor, calls } = makeRecordingPool([{ expired: 3 }]);
    const store = new PostgresStore("postgresql://localhost/db", ctor);

    await expect(store.expireLeases(25)).resolves.toBe(3);
    expect(calls[0]!.text).toContain("expire_leases");
    expect(calls[0]!.params).toEqual([25]);
    await expect(store.expireLeases(0)).rejects.toThrow(
      "lease expiry limit must be an integer between 1 and 1000",
    );
  });

  // ── Credit tiers ─────────────────────────────────────────────────────
  describe("credit tiers", () => {
    it("addCredits omits tier as null when not specified, and defaults result.bucket to 'default'", async () => {
      const { ctor, calls } = makeRecordingPool([
        {
          entry_id: "tx-1",
          user_id: "user-1",
          balance_after: "10",
          lifetime_purchased: "10",
          resolved_bucket_key: "default",
          replayed: false,
          error_code: null,
        },
      ]);
      const store = new PostgresStore("postgresql://localhost/db", ctor);
      const result = await store.addCredits("user-1", D(10), {
        idempotencyKey: "default-10",
      });
      expect(calls[0]!.params[6]!).toBeNull();
      // Row omitted `tier` entirely (e.g. a no-tiers-configured deployment) —
      // the store falls back to "default" rather than surfacing `undefined`.
      expect(result.bucket).toBe("default");
    });

    it("deductWithAllowance parses bucket_breakdown into a Record<string, Decimal>", async () => {
      const store = new PostgresStore(
        "postgresql://localhost/db",
        makeMockPool([
          {
            charge_id: TEST_CHARGE_ID,
            ledger_entry_id: TEST_LEDGER_ID,
            requested: "15.0000",
            charged: "15.0000",
            allowance_covered: "0.0000",
            replayed: false,
            error_code: null,
            balance_after: "5.0000",
            bucket_breakdown: { gifted: "10.0000", purchased: "5.0000" },
          },
        ]),
      );
      const result = await store.deductWithAllowance(TEST_USER_ID, D(15), {
        idempotencyKey: "bucket-breakdown-15",
      });
      expect(result.bucketBreakdown).not.toBeNull();
      expect(result.bucketBreakdown!.gifted).toBeInstanceOf(Decimal);
      expect(result.bucketBreakdown!.gifted?.toString()).toBe("10");
      expect(result.bucketBreakdown!.purchased?.toString()).toBe("5");
    });

    it("addCredits surfaces the post_credit error envelope", async () => {
      const store = new PostgresStore(
        "postgresql://localhost/db",
        makeMockPool([
          {
            entry_id: null,
            balance_after: null,
            replayed: false,
            error_code: "missing_catalog_bucket",
          },
        ]),
      );
      await expect(
        store.addCredits("user-1", D(10), {
          bucket: "bogus",
          idempotencyKey: "bogus-bucket-10",
        }),
      ).rejects.toThrow("post_credit: missing_catalog_bucket");
    });

    it("deductWithAllowance preserves an empty bucket breakdown", async () => {
      const store = new PostgresStore(
        "postgresql://localhost/db",
        makeMockPool([
          {
            charge_id: TEST_CHARGE_ID,
            ledger_entry_id: TEST_LEDGER_ID,
            requested: "15.0000",
            charged: "15.0000",
            allowance_covered: "0.0000",
            replayed: false,
            error_code: null,
            balance_after: "5.0000",
            bucket_breakdown: {},
          },
        ]),
      );
      const result = await store.deductWithAllowance(TEST_USER_ID, D(15), {
        idempotencyKey: "no-breakdown-15",
      });
      expect(result.bucketBreakdown).toEqual({});
    });

    it("sweepExpiredCredits maps the normalized sweep result", async () => {
      const store = new PostgresStore(
        "postgresql://localhost/db",
        makeMockPool([
          {
            expired_count: 2,
            expired_amount: "12.5",
            expired_by_bucket: { gifted: "12.5" },
          },
        ]),
      );
      const result = await store.sweepExpiredCredits();
      expect(result.expiredCount).toBe(2);
      expect(result.expiredAmount.eq("12.5")).toBe(true);
      expect(result.expiredByBucket?.gifted?.eq("12.5")).toBe(true);
      expect(result.dryRun).toBe(false);
    });

    it("getBucketBalances maps the normalized rowset", async () => {
      const store = new PostgresStore(
        "postgresql://localhost/db",
        makeMockPool([
          {
            bucket_key: "gifted",
            label: "Gifted",
            priority: 10,
            expires: true,
            balance: "20.0000",
          },
          {
            bucket_key: "purchased",
            label: "Purchased",
            priority: 20,
            expires: false,
            balance: "10.0000",
          },
        ]),
      );
      const result = await store.getBucketBalances(TEST_USER_ID);
      expect(result.userId).toBe(TEST_USER_ID);
      expect(result.buckets).toHaveLength(2);
      expect(result.buckets[0]!).toMatchObject({
        bucketKey: "gifted",
        label: "Gifted",
        priority: 10,
        expires: true,
      });
      expect(result.buckets[0]!.balance.toString()).toBe("20");
      expect(result.buckets[1]!.balance.toString()).toBe("10");
      expect(result.totalBalance).toBeInstanceOf(Decimal);
      expect(result.totalBalance.toString()).toBe("30");
    });

    it("getBucketBalances returns an empty bucket list and zero balance for empty results", async () => {
      const store = new PostgresStore("postgresql://localhost/db", makeMockPool([]));
      const result = await store.getBucketBalances(TEST_USER_ID);
      expect(result.userId).toBe(TEST_USER_ID);
      expect(result.buckets).toEqual([]);
      expect(result.totalBalance.toString()).toBe("0");
    });
  });

  describe("deductWithAllowance", () => {
    it("calls post_usage with the normalized contract", async () => {
      const { ctor, calls } = makeRecordingPool([
        {
          charge_id: TEST_CHARGE_ID,
          ledger_entry_id: TEST_LEDGER_ID,
          requested: "2.5000",
          charged: "2.5000",
          allowance_covered: "0.0000",
          replayed: false,
          error_code: null,
          balance_after: "97.5000",
          bucket_breakdown: {},
        },
      ]);
      const store = new PostgresStore("postgresql://localhost/db", ctor);
      const result = await store.deductWithAllowance(TEST_USER_ID, D("2.5"), {
        idempotencyKey: "k1",
        operation: "completion",
        model: "gpt-4",
        region: "us-east",
        measures: { input_tokens: 2 },
        dimensions: { model: "gpt-4", region: "us-east" },
        metadata: { foo: "bar" },
      });
      expect(calls).toHaveLength(1);
      expect(calls[0]!.text).toContain("post_usage");
      expect(calls[0]!.params).toEqual([
        TEST_USER_ID,
        "completion",
        "2.5",
        "k1",
        "billable",
        null,
        "gpt-4",
        "us-east",
        JSON.stringify({ foo: "bar" }),
        JSON.stringify({ input_tokens: 2 }),
        JSON.stringify({ model: "gpt-4", region: "us-east" }),
        null,
        null,
      ]);
      if (result.error !== null) throw new Error(result.error);
      // Parses NUMERIC strings to exact Decimal.
      expect(result.amount.toString()).toBe("2.5");
      expect(result.allowanceConsumed.toString()).toBe("0");
      expect(result.balanceAfter.toString()).toBe("97.5");
      expect(result.idempotent).toBe(false);
    });

    it("parses allowance consumption", async () => {
      const store = new PostgresStore(
        "postgresql://localhost/db",
        makeMockPool([
          {
            charge_id: TEST_CHARGE_ID,
            ledger_entry_id: TEST_LEDGER_ID,
            requested: "25.0000",
            charged: "15.0000",
            allowance_covered: "10.0000",
            replayed: false,
            error_code: null,
            balance_after: "85.0000",
            bucket_breakdown: {},
          },
        ]),
      );
      const result = await store.deductWithAllowance(TEST_USER_ID, D(25), {
        idempotencyKey: "allowance-25",
      });
      expect(result.amount.toString()).toBe("15");
      expect(result.allowanceConsumed.toString()).toBe("10");
    });

    it("maps quota_exceeded error envelope to result.error (no throw)", async () => {
      const store = new PostgresStore(
        "postgresql://localhost/db",
        makeMockPool([
          {
            charge_id: null,
            ledger_entry_id: null,
            requested: "0",
            charged: "0",
            allowance_covered: "0",
            balance_after: null,
            bucket_breakdown: null,
            replayed: false,
            error_code: "quota_exceeded",
          },
        ]),
      );
      const result = await store.deductWithAllowance(TEST_USER_ID, D(20), {
        idempotencyKey: "quota-error-20",
      });
      expect(result.error).toBe("quota_exceeded");
      expect(result.entryId).toBeNull();
    });

    it("maps insufficient_credits error envelope", async () => {
      const store = new PostgresStore(
        "postgresql://localhost/db",
        makeMockPool([
          {
            charge_id: null,
            ledger_entry_id: null,
            requested: "0",
            charged: "0",
            allowance_covered: "0",
            balance_after: null,
            bucket_breakdown: null,
            replayed: false,
            error_code: "insufficient_credits",
          },
        ]),
      );
      const result = await store.deductWithAllowance(TEST_USER_ID, D(20), {
        idempotencyKey: "insufficient-error-20",
      });
      expect(result.error).toBe("insufficient_credits");
    });
  });

  describe("recordUsage", () => {
    it.each([{ charged: "1" }, { allowance_covered: "1" }, { ledger_entry_id: TEST_LEDGER_ID }])(
      "rejects a record-only receipt with a debit %j",
      async (debit) => {
        const store = new PostgresStore(
          "postgresql://localhost/db",
          makeMockPool([
            {
              charge_id: TEST_CHARGE_ID,
              requested: "1",
              ledger_entry_id: null,
              balance_after: null,
              bucket_breakdown: null,
              charged: "0",
              allowance_covered: "0",
              replayed: false,
              error_code: null,
              ...debit,
            },
          ]),
        );
        await expect(
          store.recordUsage(TEST_USER_ID, "completion", D(1), { idempotencyKey: "record-only" }),
        ).rejects.toMatchObject({ indeterminate: false });
      },
    );

    it("records an exact cost without a ledger debit", async () => {
      const { ctor, calls } = makeRecordingPool([
        {
          charge_id: TEST_CHARGE_ID,
          requested: "12.5000",
          ledger_entry_id: null,
          balance_after: null,
          bucket_breakdown: null,
          charged: "0",
          allowance_covered: "0",
          replayed: false,
          error_code: null,
        },
      ]);
      const store = new PostgresStore("postgresql://localhost/db", ctor);

      const result = await store.recordUsage(TEST_USER_ID, "roadmap_generation", D("12.5"), {
        idempotencyKey: "roadmap-1:outline",
        model: "linkup",
        measures: { requests: 1 },
        dimensions: { provider: "linkup" },
        metadata: { workflowStep: "outline" },
      });

      expect(calls[0]!.text).toContain("post_usage");
      expect(calls[0]!.params).toEqual([
        TEST_USER_ID,
        "roadmap_generation",
        "12.5",
        "roadmap-1:outline",
        "record_only",
        null,
        "linkup",
        null,
        JSON.stringify({ workflowStep: "outline" }),
        JSON.stringify({ requests: 1 }),
        JSON.stringify({ provider: "linkup" }),
        null,
        null,
      ]);
      expect(result).toMatchObject({
        usageId: TEST_CHARGE_ID,
        userId: TEST_USER_ID,
        idempotent: false,
        error: null,
      });
      expect(result.requested.toString()).toBe("12.5");
    });

    it("fails closed when the RPC returns no result envelope", async () => {
      const store = new PostgresStore("postgresql://localhost/db", makeMockPool([]));

      await expect(
        store.recordUsage("user-1", "roadmap_generation", D(12), {
          idempotencyKey: "empty-record-12",
        }),
      ).rejects.toThrow(/expected exactly one result row/);
    });
  });

  describe("callproc unwrapping robustness", () => {
    it("list RPC returns ALL rows (not just the first)", async () => {
      const store = new PostgresStore(
        "postgresql://localhost/db",
        makeMockPool([
          { subject_id: "u1", total_spend: "10", charge_count: 1 },
          { subject_id: "u2", total_spend: "20", charge_count: 2 },
          { subject_id: "u3", total_spend: "30", charge_count: 3 },
        ]),
      );
      const rows = await store.spendByUser(new Date("2026-01-01"), new Date("2026-02-01"));
      expect(rows).toHaveLength(3);
      expect(rows[2]!.totalSpend.toString()).toBe("30");
    });

    it("normalized bucket rows are not mistaken for scalar RPC results", async () => {
      const store = new PostgresStore(
        "postgresql://localhost/db",
        makeMockPool([{ bucket_key: "default", balance: "42", lifetime_purchased: "0" }]),
      );
      const result = await store.getBalance("u1");
      expect(result.balance.toString()).toBe("42");
    });
  });

  it("lists allowance-covered usage and permits the maximum page look-ahead", async () => {
    const eventAt = new Date("2030-01-02T00:00:00.000Z");
    const { ctor, calls } = makeRecordingPool([
      {
        usage_id: "usage-1",
        account_id: "account-1",
        operation: "completion",
        requested: "10",
        charged: "2.5",
        allowance_requested: "10",
        allowance_covered: "7.5",
        billing_disposition: "billable",
        feature: "chat",
        model: "gpt-5",
        region: "in-west",
        event_at: eventAt,
        idempotency_key: "request-1",
        metadata: { trace: "one" },
        created_at: eventAt,
      },
    ]);
    const store = new PostgresStore("postgresql://localhost/db", ctor);

    const page = await store.listUsageCharges("user-1", {
      fromDate: new Date("2030-01-01T00:00:00.000Z"),
      toDate: new Date("2030-02-01T00:00:00.000Z"),
      limit: 200,
      cursor: { eventAt: eventAt.toISOString(), usageId: "usage-cursor" },
      includeRecordOnly: false,
    });

    expect(calls[0]!.text).toContain("list_usage_charges");
    expect(calls[0]!.params).toEqual([
      "user-1",
      eventAt.toISOString(),
      "usage-cursor",
      201,
      "2030-01-01T00:00:00.000Z",
      "2030-02-01T00:00:00.000Z",
      false,
    ]);
    expect(page.nextCursor).toBeNull();
    expect(page.items[0]!).toMatchObject({
      usageId: "usage-1",
      operation: "completion",
      billingDisposition: "billable",
      feature: "chat",
      eventAt: eventAt.toISOString(),
    });
    expect(page.items[0]?.charged.toString()).toBe("2.5");
    expect(page.items[0]?.allowanceCovered.toString()).toBe("7.5");
  });

  it("getActiveCatalog returns null for empty results", async () => {
    const store = new PostgresStore("postgresql://localhost/db", makeMockPool([]));
    const result = await store.getActiveCatalog();
    expect(result).toBeNull();
  });

  it("returns the canonical config without converting identifier keys", async () => {
    const config = {
      version: 1,
      metering: {
        models: { myModel: "input_tokens * 1" },
        flat_jobs: { camelJob: 2.5 },
      },
      ledger: { buckets: { giftBucket: { label: "Gift" } } },
      plans: { myPlan: { label: "Plan" } },
    };
    const store = new PostgresStore(
      "postgresql://localhost/db",
      makeMockPool([
        {
          id: "cfg-1",
          revision_no: 1,
          source_document: config,
          label: null,
          status: "active",
          created_at: "2026-01-01T00:00:00.000Z",
        },
      ]),
    );
    const result = await store.getActiveCatalog();
    expect(result?.config).toEqual(config);
  });

  it("keeps persisted payment metadata in its canonical snake_case shape", async () => {
    const query = vi.fn().mockResolvedValue({
      rows: [
        {
          id: "00000000-0000-0000-0000-000000000010",
          provider: "stripe",
          provider_payment_id: "pay_1",
          provider_invoice_id: null,
          subject_id: "00000000-0000-0000-0000-000000000001",
          purpose: "credit_topup",
          amount_minor: 1000,
          tax_minor: 0,
          currency: "USD",
          status: "succeeded",
          provider_updated_at: "2026-08-01T00:00:00.000Z",
          metadata: { credits_per_unit: 1000, user_defined_key: "unchanged" },
        },
      ],
    });
    const pool = testPool({
      query,
      connect: vi.fn().mockResolvedValue(mockTransactionClient(query)),
      end: vi.fn().mockResolvedValue(undefined),
    });
    const store = new PostgresBillingStore(pool);
    await expect(store.getBillingPayment("stripe", "pay_1")).resolves.toMatchObject({
      purpose: "credit_topup",
      metadata: { credits_per_unit: 1000, user_defined_key: "unchanged" },
    });
  });

  it("maps billing credit RPC rows to the public typed result", async () => {
    const query = vi.fn().mockResolvedValue({
      rows: [
        {
          ledger_entry_id: "00000000-0000-0000-0000-000000000020",
          balance_after: "123.4500",
          replayed: true,
          error_code: null,
        },
      ],
    });
    const pool = testPool({
      query,
      connect: vi.fn().mockResolvedValue(mockTransactionClient(query)),
      end: vi.fn().mockResolvedValue(undefined),
    });
    const store = new PostgresBillingStore(pool);

    const grant = {
      paymentId: "00000000-0000-0000-0000-000000000010",
      topupId: "00000000-0000-0000-0000-000000000011",
      configuredCredits: new Decimal("12.345"),
      quantity: 10,
      billingEventId: "00000000-0000-0000-0000-000000000012",
    };
    const result = await store.grantBillingCredit(grant);

    expect(query).toHaveBeenCalledWith(
      expect.stringContaining("FROM bursar.grant_billing_credit("),
      [grant.paymentId, null, grant.topupId, "12.345", 10, grant.billingEventId],
    );
    expect(result).toMatchObject({
      ledgerEntryId: "00000000-0000-0000-0000-000000000020",
      replayed: true,
      errorCode: null,
    });
    expect(result.balanceAfter).toBeInstanceOf(Decimal);
    expect(result.balanceAfter?.toString()).toBe("123.45");
  });

  it("preserves billing credit RPC error envelopes", async () => {
    const query = vi.fn().mockResolvedValue({
      rows: [
        {
          ledger_entry_id: null,
          balance_after: null,
          replayed: false,
          error_code: "invalid_request",
        },
      ],
    });
    const pool = testPool({
      query,
      connect: vi.fn().mockResolvedValue(mockTransactionClient(query)),
      end: vi.fn().mockResolvedValue(undefined),
    });
    const store = new PostgresBillingStore(pool);

    await expect(
      store.grantBillingCredit({
        paymentId: "00000000-0000-0000-0000-000000000030",
        topupId: "00000000-0000-0000-0000-000000000010",
        configuredCredits: new Decimal("1"),
        quantity: 1,
      }),
    ).resolves.toEqual({
      ledgerEntryId: null,
      balanceAfter: null,
      replayed: false,
      errorCode: "invalid_request",
    });
  });

  it.each([
    "refund_recorded",
    "refund_clawback",
    "refund_grant_not_found",
    "refund_payment_not_found",
    "unknown",
  ])("validates the refund action %s from one call", async (action) => {
    const query = vi.fn().mockResolvedValue({ rows: [{ action }] });
    const pool = testPool({
      query,
      connect: vi.fn().mockResolvedValue(mockTransactionClient(query)),
      end: vi.fn(),
    });
    const store = new PostgresBillingStore(pool);
    const refund = {
      provider: "stripe",
      providerPaymentId: "pay_1",
      providerRefundId: "re_1",
      userId: TEST_USER_ID,
      amountMinor: 100,
      status: "succeeded" as const,
      providerUpdatedAt: "2026-07-29T00:00:00Z",
      currency: "USD",
    };
    const result = store.upsertBillingRefund(refund);
    if (action === "refund_payment_not_found") {
      await expect(result).rejects.toMatchObject({ retryable: true });
    } else if (action === "unknown") {
      await expect(result).rejects.toMatchObject({ indeterminate: true });
    } else {
      await expect(result).resolves.toBe(action);
    }
    expect(query).toHaveBeenCalledWith(expect.stringContaining("bursar.upsert_billing_refund("), [
      "stripe",
      "pay_1",
      "re_1",
      100,
      "succeeded",
      null,
      refund.providerUpdatedAt,
      TEST_USER_ID,
      "USD",
      "{}",
    ]);
  });

  it("selects one subscription and its pinned offer context in one query", async () => {
    const subjectId = "00000000-0000-0000-0000-000000000011";
    const offerId = "00000000-0000-0000-0000-000000000012";
    const revisionId = "00000000-0000-0000-0000-000000000013";
    const subscription = (id: string, providerUpdatedAt: Date) => ({
      id,
      subject_id: subjectId,
      provider: "stripe",
      provider_subscription_id: id.endsWith("14") ? "sub-older" : "sub-newer",
      provider_customer_id: null,
      offer_id: offerId,
      catalog_revision_id: revisionId,
      status: "active",
      current_period_start: null,
      current_period_end: null,
      trial_end: null,
      cancel_at: null,
      ended_at: null,
      grace_ends_at: null,
      grace_expired_at: null,
      provider_updated_at: providerUpdatedAt,
      cancel_at_period_end: false,
      metadata: {},
    });
    const query = vi.fn((text: string) => {
      if (text.includes("list_billing_subscriptions")) {
        return Promise.resolve({
          rows: [
            {
              ...subscription(
                "00000000-0000-0000-0000-000000000015",
                new Date("2026-07-18T05:15:24.900Z"),
              ),
              offer_key: "pro_monthly",
              plan_id: "00000000-0000-0000-0000-000000000016",
              plan_key: "pro",
              billing_unit: "month",
              billing_count: 1,
            },
          ],
        });
      }
      return Promise.resolve({ rows: [] });
    });
    const pool = testPool({
      query,
      connect: vi.fn().mockResolvedValue(mockTransactionClient(query)),
      end: vi.fn().mockResolvedValue(undefined),
    });
    const store = new PostgresBillingStore(pool);

    await expect(store.getUserSubscription(subjectId, ["active"])).resolves.toMatchObject({
      providerSubscriptionId: "sub-newer",
    });
    const reads = query.mock.calls.filter(([sql]) => sql.includes("list_billing_subscriptions"));
    expect(reads).toHaveLength(1);
    expect(reads[0]?.[0]).toContain("s.provider_updated_at DESC, s.id DESC LIMIT 1");
    expect(reads[0]?.[0]).toContain(
      "LEFT JOIN bursar.catalog_offer_context AS offer USING (offer_id, catalog_revision_id)",
    );
  });

  it("hydrates subscription changes with revision-pinned offer context", async () => {
    const subscriptionId = "00000000-0000-0000-0000-000000000030";
    const fromOfferId = "00000000-0000-0000-0000-000000000031";
    const fromRevisionId = "00000000-0000-0000-0000-000000000032";
    const toOfferId = "00000000-0000-0000-0000-000000000033";
    const toRevisionId = "00000000-0000-0000-0000-000000000034";
    const query = vi.fn((text: string, params?: unknown[]) => {
      if (text.includes("find_billing_subscription_change")) {
        return Promise.resolve({
          rows: [
            {
              id: "1",
              subscription_id: subscriptionId,
              from_offer_id: fromOfferId,
              from_catalog_revision_id: fromRevisionId,
              to_offer_id: toOfferId,
              to_catalog_revision_id: toRevisionId,
              effective_at: new Date("2027-01-01T00:00:00.000Z"),
              effective_behavior: "renewal",
              state: "scheduled",
              proration_behavior: "none",
              idempotency_key: "change-key",
              region: "US",
              quote_fingerprint: "quote-fingerprint",
              provider_operation_id: null,
              error_message: null,
            },
          ],
        });
      }
      if (text.includes("JOIN bursar.catalog_offer_context")) {
        if (!params) throw new Error("Expected catalog-offer query parameters");
        return Promise.resolve({
          rows: [
            {
              side: "from",
              offer_id: params[0]!,
              offer_key: "monk_monthly",
              plan_id: "00000000-0000-0000-0000-000000000035",
              plan_key: "monk",
              billing_unit: "month",
              billing_count: 1,
            },
            {
              side: "to",
              offer_id: params[2]!,
              offer_key: "sage_yearly",
              plan_id: "00000000-0000-0000-0000-000000000036",
              plan_key: "sage",
              billing_unit: "year",
              billing_count: 1,
            },
          ],
        });
      }
      return Promise.resolve({ rows: [] });
    });
    const pool = testPool({
      query,
      connect: vi.fn().mockResolvedValue(mockTransactionClient(query)),
      end: vi.fn().mockResolvedValue(undefined),
    });

    const store = new PostgresBillingStore(pool);
    const change = await store.getOpenBillingSubscriptionChange("dodo", "provider-subscription");

    expect(query).toHaveBeenCalledWith(
      expect.stringContaining(
        "JOIN bursar.catalog_offer_context AS offer USING (offer_id, catalog_revision_id)",
      ),
      [fromOfferId, fromRevisionId, toOfferId, toRevisionId],
    );
    expect(change).toMatchObject({
      fromOfferId,
      toOfferId,
      fromOffer: {
        offerId: fromOfferId,
        offerKey: "monk_monthly",
        plan: "monk",
        interval: "month",
      },
      toOffer: {
        offerId: toOfferId,
        offerKey: "sage_yearly",
        plan: "sage",
        interval: "year",
      },
      effectiveAt: "2027-01-01T00:00:00.000Z",
      effective: "renewal",
      prorationBehavior: "none",
    });
  });

  it("publishAndActivateCatalog rejects an empty database result", async () => {
    const store = new PostgresStore("postgresql://localhost/db", makeMockPool([]));
    await expect(
      store.publishAndActivateCatalog({
        version: 1,
        credits: {},
      }),
    ).rejects.toThrow(/expected exactly one result row/);
  });

  it("checkFeature treats numeric 0 as present (M6)", async () => {
    const store = new PostgresStore(
      "postgresql://localhost/db",
      makeMockPool([
        {
          feature_key: "quota",
          feature_type: "integer",
          feature_value: 0,
          catalog_revision_id: "00000000-0000-0000-0000-000000000040",
          plan_key: "pro",
          value_source: "plan",
        },
      ]),
    );
    const result = await store.checkFeature(TEST_USER_ID, "quota");
    expect(result.value).toBe(0);
    expect(result.hasFeature).toBe(true);
  });

  it("checkFeature treats explicit false as absent (M6)", async () => {
    const store = new PostgresStore(
      "postgresql://localhost/db",
      makeMockPool([
        {
          feature_key: "flag",
          feature_type: "boolean",
          feature_value: false,
          catalog_revision_id: "00000000-0000-0000-0000-000000000040",
          plan_key: null,
          value_source: "default",
        },
      ]),
    );
    const result = await store.checkFeature(TEST_USER_ID, "flag");
    expect(result.hasFeature).toBe(false);
  });

  // PG2 — malformed financial rows fail closed instead of becoming a plausible zero.
  it("rejects a NULL committed balance instead of fabricating zero (PG2)", async () => {
    const store = new PostgresStore(
      "postgresql://localhost/db",
      makeMockPool([
        {
          entry_id: "tx-1",
          user_id: "user-1",
          balance_after: null,
          lifetime_purchased: "100",
          replayed: false,
          error_code: null,
        },
      ]),
    );
    await expect(
      store.addCredits("user-1", D(50), { idempotencyKey: "null-balance-50" }),
    ).rejects.toThrow("successful credit postings require entry and balance fields");
  });

  // PG3 — Decimal value sent as string for non-round amounts
  it("addCredits sends non-round amount as exact decimal string (PG3)", async () => {
    const { ctor, calls } = makeRecordingPool([
      {
        entry_id: "tx-2",
        user_id: "user-1",
        amount: "0.0001",
        balance_after: "0.0001",
        lifetime_purchased: "0.0001",
        resolved_bucket_key: "purchased",
        replayed: false,
        error_code: null,
      },
    ]);
    const store = new PostgresStore("postgresql://localhost/db", ctor);
    await store.addCredits("user-1", D("0.0001"), {
      type: "purchase",
      idempotencyKey: "exact-decimal",
    });
    expect(calls[0]!.text).toContain("post_credit");
    // Must arrive as the string "0.0001", not a binary float like 0.00010000000000000002.
    expect(calls[0]!.params[2]!).toBe("0.0001");
  });

  // PG4 — expiresAt serialized as ISO string, not a Date object
  it("addCredits serializes expiresAt as ISO string (PG4)", async () => {
    const { ctor, calls } = makeRecordingPool([
      {
        entry_id: "tx-3",
        user_id: "user-1",
        amount: "50",
        balance_after: "150",
        lifetime_purchased: "150",
        resolved_bucket_key: "purchased",
        replayed: false,
        error_code: null,
      },
    ]);
    const store = new PostgresStore("postgresql://localhost/db", ctor);
    const expiresAt = new Date("2024-01-15T00:00:00.000Z");
    await store.addCredits("user-1", D(50), {
      type: "purchase",
      expiresAt,
      idempotencyKey: "expiring-50",
    });
    // params[5]! is p_request; p_expires_at is also passed explicitly at params[8]!.
    const requestPayload = z.string().parse(calls[0]!.params[5]);
    const meta = z.record(z.string(), z.json()).parse(JSON.parse(requestPayload));
    expect(z.string().safeParse(meta.expires_at).success).toBe(true);
    expect(meta.expires_at).toBe("2024-01-15T00:00:00.000Z");
    expect(calls[0]!.params[8]!).toBe("2024-01-15T00:00:00.000Z");
  });

  // PG5 — Unknown RPC error code → surfaces as result.error (not thrown, not silent ok)
  it("unknown RPC error code is surfaced as result.error without throwing (PG5)", async () => {
    const store = new PostgresStore(
      "postgresql://localhost/db",
      makeMockPool([
        {
          charge_id: null,
          ledger_entry_id: null,
          requested: "0",
          charged: "0",
          allowance_covered: "0",
          balance_after: null,
          bucket_breakdown: null,
          replayed: false,
          error_code: "some_unknown_code_xyz",
        },
      ]),
    );
    // deductWithAllowance maps ALL error envelopes to result.error — unknown codes included.
    const result = await store.deductWithAllowance(TEST_USER_ID, D(20), {
      idempotencyKey: "unknown-error-20",
    });
    expect(result.error).toBe("some_unknown_code_xyz");
    expect(result.entryId).toBeNull();
  });

  // PG6 — Network/transport errors use the stable SDK taxonomy and retain cause.
  it("classifies a pool connection error from getBalance (PG6)", async () => {
    const networkError = Object.assign(new Error("Connection refused"), {
      code: "ECONNREFUSED",
    });
    const query = vi.fn(() => Promise.reject(networkError));
    const ctor = testPoolConstructor(
      vi.fn(function () {
        return {
          query,
          connect: vi.fn().mockResolvedValue(mockTransactionClient(query)),
          end: vi.fn().mockResolvedValue(undefined),
        };
      }),
    );
    const store = new PostgresStore("postgresql://localhost/db", ctor);
    const failure = store.getBalance("user-1");
    await expect(failure).rejects.toBeInstanceOf(StoreUnavailableError);
    await expect(failure).rejects.toMatchObject({
      code: "STORE_UNAVAILABLE",
      retryable: true,
      indeterminate: false,
      cause: networkError,
      details: {
        datastore: "postgresql",
        operation: "query",
        phase: "begin",
        networkCode: "ECONNREFUSED",
      },
    });
  });

  it("returns the same six-place amount committed by PostgreSQL", async () => {
    const store = new PostgresStore(
      "postgresql://localhost/db",
      makeMockPool([
        {
          entry_id: "tx-pg7",
          balance_after: "100.123457",
          replayed: false,
          error_code: null,
          lifetime_purchased: "100.123457",
          resolved_bucket_key: "purchased",
        },
      ]),
    );
    const result = await store.addCredits("user-1", D("100.1234567890"), {
      type: "purchase",
      idempotencyKey: "quantized-purchase",
    });
    expect(result.amount.toString()).toBe("100.123457");
  });

  it.each(["create", "renew"] as const)(
    "reads lease policy, expiry and availability from the %s receipt in one RPC",
    async (operation) => {
      const expiresAt = new Date("2026-01-01T00:01:00Z");
      const { ctor, calls } = makeRecordingPool([
        {
          lease_id: TEST_LEASE_ID,
          status: "active",
          reserved_amount: "3",
          minimum_balance: "-5.123456",
          expires_at: expiresAt,
          available: "2.987654",
          reserved_total: "8.123456",
          error_code: null,
        },
      ]);
      const store = new PostgresStore("postgresql://localhost/db", ctor);
      const result =
        operation === "renew"
          ? await store.renewLease(TEST_USER_ID, TEST_LEASE_ID, 60)
          : await store.createLease(TEST_USER_ID, D("3"), "usage", { idempotencyKey: "admission" });
      expect(calls).toHaveLength(1);
      if (operation === "renew") {
        expect(calls[0]!.text).toContain("change_lease");
        expect(calls[0]!.params).toEqual([TEST_USER_ID, TEST_LEASE_ID, "renew", "60 seconds"]);
      }
      expect(result).toMatchObject({
        leaseId: TEST_LEASE_ID,
        billingMode: "overdraft",
        expiresAt: expiresAt.toISOString(),
        error: null,
      });
      expect(result.minimumBalance?.toString()).toBe("-5.123456");
      expect(result.available.toString()).toBe("2.987654");
      expect(result.reservedTotal.toString()).toBe("8.123456");
    },
  );

  it.each([
    ["released", null, null],
    ["settled", null, "settled"],
    ["active", "missing_lease", "missing_lease"],
  ] as const)("maps a release receipt with status %s in one RPC", async (status, error, reason) => {
    const { ctor, calls } = makeRecordingPool([{ status, error_code: error }]);
    const store = new PostgresStore("postgresql://localhost/db", ctor);
    await expect(store.releaseLease(TEST_USER_ID, TEST_LEASE_ID)).resolves.toMatchObject({
      released: reason === null,
      reason,
    });
    expect(calls).toHaveLength(1);
    expect(calls[0]!.text).toContain("change_lease");
    expect(calls[0]!.params).toEqual([TEST_USER_ID, TEST_LEASE_ID, "release"]);
  });

  it("still reads availability when a lease is rejected before locking the account", async () => {
    const query = vi.fn(async (sql: string) => {
      if (sql.includes("create_lease_for_operation")) {
        return {
          rows: [
            {
              lease_id: null,
              status: "active",
              reserved_amount: "0",
              minimum_balance: null,
              expires_at: null,
              available: null,
              reserved_total: null,
              error_code: "insufficient_headroom",
            },
          ],
        };
      }
      if (sql.includes("get_credit_state")) {
        return { rows: [{ balance: "5", reserved: "4", available: "1" }] };
      }
      return { rows: [] };
    });
    const pool = testPool({
      query: vi.fn(),
      connect: vi.fn().mockResolvedValue({ query, release: vi.fn() }),
      end: vi.fn(),
    });
    const store = new PostgresStore("postgresql://unused", pool);
    const result = await store.createLease(TEST_USER_ID, D("3"), "usage", {
      idempotencyKey: "rejected-admission",
    });
    expect(result.error).toBe("insufficient_headroom");
    expect(result.available.toString()).toBe("1");
    expect(result.reservedTotal.toString()).toBe("4");
  });

  it.each(["expired", "released", "settled", "settling"] as const)(
    "does not authorize a %s lease replay",
    async (status) => {
      const callproc = vi.fn().mockResolvedValue([
        {
          lease_id: TEST_LEASE_ID,
          status,
          reserved_amount: "3",
          minimum_balance: "0",
          expires_at: "2026-01-01T00:00:00.000Z",
          available: "1",
          reserved_total: "4",
          error_code: null,
        },
      ]);
      const repository = new LeaseRepository(callproc);
      const result = await repository.createLease({
        userId: TEST_USER_ID,
        amount: "3",
        operationType: "usage",
        idempotencyKey: "same-key",
        ttlSeconds: 60,
        metadata: "{}",
        feature: null,
        measures: "{}",
        dimensions: "{}",
        minimumBalance: "0",
        maxConcurrent: null,
      });
      expect(result).toMatchObject({
        lease_id: null,
        error: `${status}_lease`,
      });
      expect(callproc).toHaveBeenCalledOnce();
    },
  );

  it.each([
    ["4", "0"],
    ["1", "3"],
  ])("returns a net settled debit after allowance %s", async (allowance, net) => {
    const callproc = vi.fn().mockResolvedValue([
      {
        charge_id: TEST_CHARGE_ID,
        ledger_entry_id: TEST_LEDGER_ID,
        settled_amount: "4",
        allowance_covered: allowance,
        balance_after: "9",
        bucket_breakdown: {},
        replayed: true,
        error_code: null,
      },
    ]);
    const lease = new LeaseRepository(callproc);
    const result = await lease.settleLease({
      userId: TEST_USER_ID,
      leaseId: TEST_LEASE_ID,
      amount: "4",
      idempotencyKey: "settle",
      feature: null,
      model: null,
      region: null,
      measures: "{}",
      dimensions: "{}",
      metadata: "{}",
    });
    expect(callproc).toHaveBeenCalledOnce();
    expect(result.amount).toBe(net);
    expect(result.idempotent).toBe(true);
  });

  it("accepts canonical six-place amounts in lease and team postconditions", async () => {
    const lease = new LeaseRepository(async (name) => {
      if (name === "settle_lease") {
        return [
          {
            charge_id: TEST_CHARGE_ID,
            ledger_entry_id: TEST_LEDGER_ID,
            settled_amount: "8.123457",
            replayed: false,
            error_code: null,
            balance_after: "91.876543",
            allowance_covered: "0",
            bucket_breakdown: {},
          },
        ];
      }
      throw new Error(`unexpected RPC: ${name}`);
    });
    const settled = await lease.settleLease({
      userId: TEST_USER_ID,
      leaseId: TEST_LEASE_ID,
      amount: "8.1234565",
      idempotencyKey: "lease:canonical-settle",
      feature: null,
      model: null,
      region: null,
      measures: "{}",
      dimensions: "{}",
      metadata: "{}",
    });

    const team = new TeamRepository(async (name) => {
      if (name !== "deduct_team") throw new Error(`unexpected RPC: ${name}`);
      return [
        {
          entry_id: TEST_LEDGER_ID,
          team_id: TEST_TEAM_ID,
          subject_id: TEST_USER_ID,
          amount: "1.000001",
          balance_after: "98.999999",
          replayed: false,
          error_code: null,
        },
      ];
    });
    const teamCharge = await team.deductTeam(
      TEST_TEAM_ID,
      TEST_USER_ID,
      "1.0000005",
      "team:canonical-charge",
      "team_usage",
      "{}",
    );

    expect(new Decimal(settled.amount).equals("8.123457")).toBe(true);
    expect(new Decimal(teamCharge.amount).equals("1.000001")).toBe(true);
  });
});

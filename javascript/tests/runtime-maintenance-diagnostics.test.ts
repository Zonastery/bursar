import { describe, expect, it, vi } from "vitest";

import type { PostgresPool } from "../src/shared/postgres-client.js";
import type { PostgresParams } from "../src/shared/json.js";
import type { UsageAnalyticsStore, UsageChargeStore } from "../src/credits/types/index.js";
import type { UsageEventSink } from "../src/storage/ports.js";
import {
  RuntimeDiagnosticsTracker,
  type OutboxStatusSnapshot,
} from "../src/storage/diagnostics.js";
import { BursarMaintenance } from "../src/storage/maintenance.js";
import { PostgresStorageRepository } from "../src/storage/postgres-repository.js";
import { createBursarRuntime } from "../src/storage/runtime.js";

const TENANT_ID = "00000000-0000-0000-0000-000000000001";

describe("Bursar maintenance", () => {
  it.each([
    { has_more: "true" },
    { has_more: 1 },
    { counts: { expired_leases: true } },
    { counts: { expired_leases: "7" } },
    { counts: { expired_leases: 9007199254740992 } },
  ])("rejects malformed result values", async (value) => {
    const maintenance = new BursarMaintenance(async () => [
      { maintenance_result: { status: "completed", ...value } },
    ]);
    await expect(maintenance.runOnce()).rejects.toThrow();
  });

  it("parses tenant and operator results and propagates failures", async () => {
    const query = vi.fn(async (_sql: string, _params?: PostgresParams) => [
      {
        maintenance_result: {
          status: "partial",
          has_more: true,
          counts: { expired_leases: 7 },
          errors: [{ tenant_id: TENANT_ID, step: "expire_leases", code: "XX000" }],
        },
      },
    ]);
    await expect(new BursarMaintenance(query).runOnce(7)).resolves.toMatchObject({
      status: "partial",
      hasMore: true,
      counts: { expiredLeases: 7 },
      errors: [{ tenantId: TENANT_ID, step: "expire_leases", code: "XX000" }],
    });
    expect(query).toHaveBeenCalledWith(expect.stringContaining("run_tenant_maintenance"), [7]);
    await new BursarMaintenance(query, true).runOnce();
    expect(query).toHaveBeenLastCalledWith(expect.stringContaining("run_maintenance"), [100]);
    await expect(
      new BursarMaintenance(async () => {
        throw new Error("offline");
      }).runOnce(),
    ).rejects.toThrow("offline");
    await expect(new BursarMaintenance(query).runOnce(0)).rejects.toThrow(RangeError);
  });
});

describe("Bursar runtime diagnostics", () => {
  it("checks financial PostgreSQL using the tenant connection when the operator is unavailable", async () => {
    const tenantQuery = vi.fn(async (sql: string) => ({
      rows: sql.includes("bursar_reachable") ? [{ bursar_reachable: 1 }] : [],
    }));
    const tenant: PostgresPool = {
      query: tenantQuery,
      connect: vi.fn().mockResolvedValue({ query: tenantQuery, release: vi.fn() }),
      end: vi.fn(),
    };
    const operator: PostgresPool = {
      query: vi.fn(),
      connect: vi.fn().mockRejectedValue(new Error("offline")),
      end: vi.fn(),
    };
    const runtime = await createBursarRuntime({
      postgres: tenant,
      operatorPostgres: operator,
      tenantId: TENANT_ID,
      providerEnvironment: "test",
      outbox: false,
    });
    try {
      await runtime.start({ loadCatalog: false });
      await expect(runtime.checkDependencies()).resolves.toMatchObject({
        postgres: { status: "ok" },
        outbox: { status: "error" },
      });
    } finally {
      await runtime.close();
    }
  });
  it("keeps state local and reports exact outbox counts", async () => {
    const getOutboxStatus = vi.fn(async (): Promise<OutboxStatusSnapshot> => ({
      pendingCount: 2,
      processingCount: 1,
      deliveredCount: 5,
      deadLetterCount: 0,
      oldestPendingAt: "2026-08-10T00:00:00.000Z",
    }));
    const checkPostgres = vi.fn(async () => undefined);
    const getCatalogRevision = vi.fn(async () => ({ id: "revision-id", version: 4 }));
    const tracker = new RuntimeDiagnosticsTracker(
      { checkPostgres, getCatalogRevision, getOutboxStatus },
      true,
    );

    expect(tracker.state({ started: true, closed: false, catalogLoaded: true })).toMatchObject({
      ready: false,
      financialReady: true,
      projectionReady: false,
      degraded: true,
      worker: { lifecycle: "not_started" },
    });
    expect(checkPostgres).not.toHaveBeenCalled();
    expect(getCatalogRevision).not.toHaveBeenCalled();
    expect(getOutboxStatus).not.toHaveBeenCalled();

    tracker.markWorkerStarted();
    const diagnostics = await tracker.checkDependencies({
      started: true,
      closed: false,
      catalogLoaded: true,
    });
    expect(diagnostics).toMatchObject({
      ready: true,
      financialReady: true,
      projectionReady: true,
      degraded: false,
      postgres: { status: "ok" },
      catalog: { status: "ok", currentRevision: 4 },
      outbox: { status: "ok", snapshot: { pendingCount: 2 } },
    });
    expect(getOutboxStatus).toHaveBeenCalledWith();
  });

  it("reports optional projection degradation without hiding financial readiness", async () => {
    const deadLetters = new RuntimeDiagnosticsTracker(
      {
        checkPostgres: async () => undefined,
        getCatalogRevision: async () => ({ id: "revision-id", version: 4 }),
        getOutboxStatus: async () => ({
          pendingCount: 0,
          processingCount: 0,
          deliveredCount: 5,
          deadLetterCount: 1,
          oldestPendingAt: null,
        }),
      },
      true,
    );
    deadLetters.markWorkerStarted();

    await expect(
      deadLetters.checkDependencies({ started: true, closed: false, catalogLoaded: true }),
    ).resolves.toMatchObject({
      ready: false,
      financialReady: true,
      projectionReady: false,
      degraded: true,
      outbox: { status: "ok", snapshot: { deadLetterCount: 1 } },
    });

    const unavailable = new RuntimeDiagnosticsTracker(
      {
        checkPostgres: async () => undefined,
        getCatalogRevision: async () => ({ id: "revision-id", version: 4 }),
        getOutboxStatus: async () => Promise.reject(new Error("private outbox failure")),
      },
      true,
    );
    unavailable.markWorkerStarted();
    await expect(
      unavailable.checkDependencies({ started: true, closed: false, catalogLoaded: true }),
    ).resolves.toMatchObject({
      ready: false,
      financialReady: true,
      projectionReady: false,
      degraded: true,
      outbox: { status: "error", error: "outbox_check_failed:Error" },
    });
  });

  it("validates a configured projection schema before declaring startup complete", async () => {
    const order: string[] = [];
    const pool: PostgresPool = {
      query: vi.fn().mockResolvedValue({ rows: [] }),
      connect: vi
        .fn()
        .mockResolvedValue({ query: vi.fn().mockResolvedValue({ rows: [] }), release: vi.fn() }),
      end: vi.fn().mockResolvedValue(undefined),
    };
    const runtime = await createBursarRuntime({
      postgres: pool,
      operatorPostgres: new Proxy(pool, {}),
      tenantId: TENANT_ID,
      providerEnvironment: "test",
      clickhouse: {
        initialize: async () => {
          order.push("initialize");
        },
        checkSchemaCompatibility: async () => {
          order.push("check");
        },
        tenantId: TENANT_ID,
        writeUsage: async () => undefined,
        spendByUser: async () => [],
        spendByModel: async () => [],
        topUsers: async () => [],
        dailySpend: async () => [],
        listUsageCharges: async () => ({ items: [], nextCursor: null }),
        aggregateStats: async () => {
          throw new Error("not used");
        },
      } satisfies UsageEventSink & UsageAnalyticsStore & UsageChargeStore,
      outbox: false,
    });

    await runtime.start({ loadCatalog: false });

    expect(order).toEqual(["initialize", "check"]);
    expect(runtime.health()).toMatchObject({
      ready: false,
      financialReady: false,
      projectionReady: true,
      degraded: false,
    });
    await runtime.close();
  });

  it("does not expose active-check exception messages", async () => {
    const tracker = new RuntimeDiagnosticsTracker(
      {
        checkPostgres: async () => {
          throw new Error("postgresql://user:secret@example.invalid/customer-42");
        },
        getCatalogRevision: async () => null,
      },
      false,
    );

    const diagnostics = await tracker.checkDependencies({
      started: true,
      closed: false,
      catalogLoaded: true,
    });

    expect(diagnostics.postgres.error).toBe("postgres_check_failed:Error");
    expect(diagnostics.postgres.error).not.toContain("secret");
  });

  it("owns facades and adapts options-object outbox stats", async () => {
    const stats = vi
      .spyOn(PostgresStorageRepository.prototype, "stats")
      .mockImplementation(async () => ({
        pendingCount: 3,
        processingCount: 0,
        deliveredCount: 9,
        deadLetterCount: 1,
        oldestPendingAt: null,
      }));
    const query = vi.fn(async (sql: string) => ({
      rows: sql.includes("SELECT 1 AS bursar_reachable") ? [{ bursar_reachable: 1 }] : [],
    }));
    const pool: PostgresPool = {
      query: vi.fn().mockResolvedValue({ rows: [] }),
      connect: vi.fn().mockResolvedValue({ query, release: vi.fn() }),
      end: vi.fn().mockResolvedValue(undefined),
    };
    const runtime = await createBursarRuntime({
      postgres: pool,
      operatorPostgres: new Proxy(pool, {}),
      tenantId: TENANT_ID,
      providerEnvironment: "test",
    });
    const getActive = vi
      .spyOn(runtime.bursar.catalog, "getActive")
      .mockResolvedValue({ id: "revision-id", version: 5, config: {} });

    expect(runtime.maintenance).toBeInstanceOf(BursarMaintenance);
    runtime.state();
    expect(query).not.toHaveBeenCalled();
    expect(getActive).not.toHaveBeenCalled();

    const diagnostics = await runtime.checkDependencies();
    expect(diagnostics.outbox).toMatchObject({
      status: "ok",
      snapshot: { deadLetterCount: 1 },
    });
    expect(stats).toHaveBeenCalledWith();
    await runtime.close();
    stats.mockRestore();
  });
});

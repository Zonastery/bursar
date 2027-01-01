import { readFileSync } from "node:fs";

import {
  metrics,
  SpanStatusCode,
  trace,
  type Attributes,
  type Meter,
  type Span,
  type Tracer,
} from "@opentelemetry/api";
import { Decimal } from "decimal.js";
import { describe, expect, it, vi } from "vitest";
import { z } from "zod";

import { CreditsService } from "../src/credits/service.js";
import { PostgresStore } from "../src/credits/postgres/store.js";
import { PostgresBillingStore } from "../src/billing/postgres/store.js";
import type { CreditStore } from "../src/credits/store.js";
import type { PricingEngine } from "../src/engine.js";
import { StoreTimeoutError } from "../src/errors.js";
import { PostgresClient, type PostgresPool } from "../src/shared/postgres-client.js";
import {
  BURSAR_INSTRUMENTATION_SCOPE,
  BURSAR_INSTRUMENTATION_VERSION,
  getDefaultInstrumentation,
  NOOP_INSTRUMENTATION,
  sanitizeTelemetryAttributes,
  setDefaultInstrumentation,
  telemetryErrorAttributes,
  type Instrumentation,
  type TelemetryAttributes,
} from "../src/telemetry/index.js";
import {
  createOpenTelemetryInstrumentation,
  OpenTelemetryInstrumentation,
} from "../src/telemetry/opentelemetry.js";

const expectedOperations = z
  .array(z.string())
  .parse(
    JSON.parse(
      readFileSync(
        new URL("../../tests/parity/telemetry_operations.json", import.meta.url),
        "utf8",
      ),
    ),
  );

interface RecordingOperation {
  operation: string;
  attributes?: TelemetryAttributes;
}

class RecordingInstrumentation implements Instrumentation {
  readonly operations: RecordingOperation[] = [];

  async run<T>(
    operation: string,
    attributes: TelemetryAttributes | undefined,
    callback: () => Promise<T>,
  ): Promise<T> {
    const entry: RecordingOperation = { operation };
    if (attributes !== undefined) entry.attributes = attributes;
    this.operations.push(entry);
    return callback();
  }
}

function testMeter<TMeter>(meter: TMeter): Meter {
  // SAFETY: The adapter only calls the counter and histogram factories implemented by this double.
  return meter as Meter;
}

function testCreditStore<TStore>(store: TStore): CreditStore {
  // SAFETY: Each fixture implements the store operations exercised by its test.
  return store as CreditStore;
}

function testPricingEngine<TEngine>(engine: TEngine): PricingEngine {
  // SAFETY: Each fixture implements the pricing operations exercised by its test.
  return engine as PricingEngine;
}

function makeOpenTelemetryDoubles() {
  const captured = {
    active: false,
    spanName: "",
    spanAttributes: {},
    statusCodes: new Array<number>(),
    ended: 0,
    counter: new Array<{ value: number; attributes?: Attributes }>(),
    histogram: new Array<{ value: number; attributes?: Attributes }>(),
  };
  // SAFETY: The adapter only calls the three Span methods implemented by this recording double.
  const span = {
    setAttributes(attributes: Attributes) {
      Object.assign(captured.spanAttributes, attributes);
      return this;
    },
    setStatus(status: { code: number }) {
      captured.statusCodes.push(status.code);
      return this;
    },
    end() {
      captured.ended += 1;
    },
  } as Span;
  // SAFETY: The adapter only calls startActiveSpan, which this recording double implements.
  const tracer = {
    async startActiveSpan<T>(
      name: string,
      options: { attributes?: Attributes },
      callback: (activeSpan: Span) => Promise<T>,
    ): Promise<T> {
      captured.spanName = name;
      Object.assign(captured.spanAttributes, options.attributes);
      captured.active = true;
      try {
        return await callback(span);
      } finally {
        captured.active = false;
      }
    },
  } as Tracer;
  const meter = testMeter({
    createCounter() {
      return {
        add(value: number, attributes?: Attributes) {
          captured.counter.push({ value, attributes });
        },
      };
    },
    createHistogram() {
      return {
        record(value: number, attributes?: Attributes) {
          captured.histogram.push({ value, attributes });
        },
      };
    },
  });
  return { captured, meter, tracer };
}

describe("vendor-neutral telemetry", () => {
  it("instruments successful and failed durable job holds as reservations", async () => {
    const instrumentation = new RecordingInstrumentation();
    const failure = new Error("admission failed");
    const createLease = vi
      .fn()
      .mockResolvedValueOnce({
        error: null,
        status: "active",
        leaseId: "lease-1",
        userId: "private-user",
        amount: new Decimal(2),
        available: new Decimal(8),
        reservedTotal: new Decimal(2),
        minimumBalance: new Decimal(0),
        expiresAt: "2030-01-01T00:00:00Z",
      })
      .mockRejectedValueOnce(failure);
    const store = testCreditStore({
      getUserPlan: vi.fn().mockResolvedValue({ planId: null, catalogVersion: null }),
      createLease,
    });
    const engine = testPricingEngine({
      calculate: () => ({ total: new Decimal(2), breakdown: { measures: { jobs: "1" } } }),
    });
    const credits = new CreditsService(store, { engine, options: { instrumentation } });

    await expect(
      credits.holdJob("private-user", "job", { jobKey: "private-key" }),
    ).resolves.toMatchObject({ status: "active" });
    await expect(credits.holdJob("private-user", "job", { jobKey: "other" })).rejects.toBe(failure);
    await expect(credits.holdJob("private-user", "job", { jobKey: " " })).rejects.toThrow();
    expect(instrumentation.operations).toEqual([
      { operation: "credits.reserve" },
      { operation: "credits.reserve" },
      { operation: "credits.reserve" },
    ]);
    expect(JSON.stringify(instrumentation.operations)).not.toContain("private-key");
  });

  it("never trusts arbitrary error names or codes", () => {
    const failure = Object.assign(new Error("private"), {
      name: "customer_12345",
      code: "tenant_67890",
    });

    expect(telemetryErrorAttributes(failure)).toEqual({ "error.type": "error" });
  });

  it("restores nested defaults correctly when callbacks run out of order", () => {
    const first = new RecordingInstrumentation();
    const second = new RecordingInstrumentation();
    const restoreFirst = setDefaultInstrumentation(first);
    const restoreSecond = setDefaultInstrumentation(second);

    restoreFirst();
    expect(getDefaultInstrumentation()).toBe(second);
    restoreSecond();
    expect(getDefaultInstrumentation()).toBe(NOOP_INSTRUMENTATION);
  });

  it("is a no-op on success and preserves the original failure", async () => {
    await expect(
      NOOP_INSTRUMENTATION.run("credits.reserve", undefined, async () => "ok"),
    ).resolves.toBe("ok");

    const failure = new Error("private failure text");
    await expect(
      NOOP_INSTRUMENTATION.run("credits.reserve", undefined, async () => {
        throw failure;
      }),
    ).rejects.toBe(failure);
  });

  it("allows only bounded low-cardinality attributes", () => {
    expect(
      sanitizeTelemetryAttributes({
        "bursar.backend": "Postgres / Primary",
        "bursar.provider": "Dodo Payments",
        "bursar.outcome": "SUCCESS",
        "tenant.id": "tenant-secret",
        userId: "user-secret",
        idempotencyKey: "request-secret",
        metadata: { prompt: "private prompt" },
        "error.message": "private error",
      }),
    ).toEqual({
      "bursar.backend": "postgres_primary",
      "bursar.provider": "dodo_payments",
      "bursar.outcome": "success",
    });
  });

  it("keeps the instrumentation version synchronized with package.json", () => {
    const packageJson = JSON.parse(
      readFileSync(new URL("../package.json", import.meta.url), "utf8"),
    );
    const parsedPackageJson = z
      .object({ name: z.string(), version: z.string() })
      .parse(packageJson);
    expect(BURSAR_INSTRUMENTATION_SCOPE).toBe(parsedPackageJson.name);
    expect(BURSAR_INSTRUMENTATION_VERSION).toBe(parsedPackageJson.version);
  });
});

describe("OpenTelemetry API adapter", () => {
  it("records success and keeps the host context active for the callback", async () => {
    const { captured, meter, tracer } = makeOpenTelemetryDoubles();
    const instrumentation = new OpenTelemetryInstrumentation({ meter, tracer });

    await expect(
      instrumentation.run(
        "credits.reserve",
        {
          "bursar.backend": "postgres",
          "tenant.id": "tenant-secret",
        },
        async () => {
          expect(captured.active).toBe(true);
          return "reserved";
        },
      ),
    ).resolves.toBe("reserved");

    expect(captured.spanName).toBe("bursar.credits.reserve");
    expect(captured.spanAttributes).toEqual({
      "bursar.operation": "credits.reserve",
      "bursar.backend": "postgres",
      "bursar.outcome": "success",
    });
    expect(captured.statusCodes).toEqual([SpanStatusCode.OK]);
    expect(captured.counter).toHaveLength(1);
    expect(captured.histogram).toHaveLength(1);
    expect(captured.ended).toBe(1);
    expect(JSON.stringify(captured)).not.toContain("tenant-secret");
  });

  it("records normalized error type/code without the raw message", async () => {
    const { captured, meter, tracer } = makeOpenTelemetryDoubles();
    const instrumentation = new OpenTelemetryInstrumentation({ meter, tracer });
    const failure = new StoreTimeoutError("database URL and tenant are private");

    await expect(
      instrumentation.run("postgres.rpc", { "bursar.backend": "postgres" }, async () => {
        throw failure;
      }),
    ).rejects.toBe(failure);

    expect(captured.spanAttributes).toMatchObject({
      "bursar.operation": "postgres.rpc",
      "bursar.backend": "postgres",
      "bursar.outcome": "error",
      "error.type": "bursar_error",
      "error.code": "store_timeout",
    });
    expect(captured.statusCodes).toEqual([SpanStatusCode.ERROR]);
    expect(JSON.stringify(captured)).not.toContain("database URL and tenant are private");
  });

  it("uses API no-op providers when no SDK is registered", async () => {
    const tracer = vi.spyOn(trace, "getTracer");
    const meter = vi.spyOn(metrics, "getMeter");
    const instrumentation = createOpenTelemetryInstrumentation();

    await expect(
      instrumentation.run("credits.release", undefined, async () => "released"),
    ).resolves.toBe("released");

    expect(tracer).toHaveBeenCalledWith(
      BURSAR_INSTRUMENTATION_SCOPE,
      BURSAR_INSTRUMENTATION_VERSION,
    );
    expect(meter).toHaveBeenCalledWith(
      BURSAR_INSTRUMENTATION_SCOPE,
      BURSAR_INSTRUMENTATION_VERSION,
    );
    vi.restoreAllMocks();
  });
});

describe("instrumented Bursar boundaries", () => {
  it("passes store-level instrumentation to credit and billing queries", async () => {
    const instrumentation = new RecordingInstrumentation();
    const query = vi.fn().mockResolvedValue({ rows: [] });
    const options = {
      postgres: {
        query,
        connect: vi.fn().mockResolvedValue({ query, release: vi.fn() }),
        end: vi.fn(),
      },
      providerEnvironment: "test",
      tenantId: "00000000-0000-0000-0000-000000000001",
      instrumentation,
    } as const;
    await new PostgresStore(options).getActiveCatalog();
    await new PostgresBillingStore(options).getActiveCatalogDocument();
    expect(instrumentation.operations.map(({ operation }) => operation)).toEqual([
      "postgres.rpc",
      "postgres.rpc",
    ]);
  });

  it("distinguishes PostgreSQL query and RPC boundaries without SQL attributes", async () => {
    const instrumentation = new RecordingInstrumentation();
    // SAFETY: PostgresClient only uses the query, connect, and end methods implemented by this double.
    const pool = {
      query: vi.fn().mockResolvedValue({ rows: [] }),
      connect: vi.fn(),
      end: vi.fn(),
    } as PostgresPool;
    const client = new PostgresClient(pool, { instrumentation });

    await client.query("SELECT 1");
    await client.query("SELECT * FROM bursar.post_credit($1)", ["private-id"]);
    await client.query(
      "SELECT entry_id, created_at::text AS created_at FROM bursar.list_ledger($1)",
      ["private-id"],
    );
    await client.query("SELECT * FROM bursar.credit_ledger_entries");

    expect(instrumentation.operations).toEqual([
      { operation: "postgres.query", attributes: { "bursar.backend": "postgres" } },
      { operation: "postgres.rpc", attributes: { "bursar.backend": "postgres" } },
      { operation: "postgres.rpc", attributes: { "bursar.backend": "postgres" } },
      { operation: "postgres.query", attributes: { "bursar.backend": "postgres" } },
    ]);
    expect(
      expectedOperations.filter((operation) => operation.startsWith("postgres.")).sort(),
    ).toEqual(["postgres.query", "postgres.rpc"]);
    expect(JSON.stringify(instrumentation.operations)).not.toContain("private-id");
  });

  it("uses the shared operation contract for explicit credit instrumentation", async () => {
    const instrumentation = new RecordingInstrumentation();
    const failure = new Error("stop after entering operation");
    // SAFETY: The proxy intentionally throws for every store operation in this instrumentation test.
    const throwingStore = new Proxy(
      {},
      {
        get: () => () => {
          throw failure;
        },
      },
    ) as CreditStore;
    const credits = new CreditsService(throwingStore, { options: { instrumentation } });
    const ignoreFailure = async <T>(callback: () => Promise<T>): Promise<void> => {
      await expect(callback()).rejects.toBeInstanceOf(Error);
    };

    await ignoreFailure(() =>
      credits.deduct(
        "private-user",
        { operation: "completion", measures: { calls: 1 } },
        { idempotencyKey: "private-key" },
      ),
    );
    await ignoreFailure(() =>
      credits.addCredits("private-user", new Decimal(1), { idempotencyKey: "private-key" }),
    );
    await ignoreFailure(() =>
      credits.executeGrantProgram({
        trigger: "manual",
        programKey: "private-program",
        subjectId: "private-user",
        eventKey: "private-key",
      }),
    );
    await ignoreFailure(() =>
      credits.grantSubscriptionCycle("private-user", new Decimal(1), {
        idempotencyKey: "private-key",
      }),
    );
    await ignoreFailure(() =>
      credits.refundCredits("private-entry", { idempotencyKey: "private-key" }),
    );
    await ignoreFailure(() => credits.release("private-user", "private-lease"));
    await ignoreFailure(() =>
      credits.reserve("private-user", new Decimal(1), { idempotencyKey: "private-key" }),
    );
    await ignoreFailure(() => credits.settle("private-user", "private-lease", new Decimal(1)));

    const creditOperations = instrumentation.operations.map(({ operation }) => operation).sort();
    expect(creditOperations).toEqual(
      expectedOperations.filter((operation) => operation.startsWith("credits.")).sort(),
    );
    expect([...creditOperations, "postgres.query", "postgres.rpc"].sort()).toEqual(
      [...expectedOperations].sort(),
    );
    expect(JSON.stringify(instrumentation.operations)).not.toContain("private-user");
    expect(JSON.stringify(instrumentation.operations)).not.toContain("private-key");
  });
});

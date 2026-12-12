import assert from "node:assert/strict";
import { Bursar, PostgresStore, IdempotencyConflictError, InsufficientCreditsError } from "@zonastery/bursar";

const store = new PostgresStore({
  postgres: process.env.DATABASE_URL,
  tenantId: process.env.BURSAR_TENANT_ID,
  providerEnvironment: "test",
});
try {
  const sdk = new Bursar({ creditStore: store });
  await sdk.catalog.load();
  const phase = process.env.PARITY_PHASE;
  const metrics = {
    operation: "completion",
    measures: {
      tokens: "1.00",
      large: "9007199254740993.0",
      fraction: phase === "conflict" ? "1.24" : "1.2300",
    },
    dimensions: { enabled: true },
  };
  const user = process.env.PERSONAL_USER_ID;
  const metadata = {
    traceId: "0123456789abcdef0123456789abcdef",
    spanId: "0123456789abcdef",
    providerRequestId: "request",
    referenceType: "job",
    referenceId: "42",
    nullable: null,
    nested: { value: null },
    breakdown_total: "spoof",
    idempotencyKey: "spoof",
  };
  const replay = process.env.EXPECT_REPLAY === "1";
  if (phase === "fund" || phase === "fund_conflict") {
    const grant = sdk.credits.addCredits(user, "10", {
      type: "purchase",
      idempotencyKey: "personal:fund",
      metadata: { referenceType: "order", referenceId: "42", nullable: null },
      expiresAt: new Date(phase === "fund" ? "2099-01-01T00:00:00Z" : "2099-01-02T00:00:00Z"),
    });
    if (phase === "fund_conflict") await assert.rejects(grant, IdempotencyConflictError);
    else assert.equal((await grant).idempotent, replay);
  } else if (phase === "overdraw") {
    await assert.rejects(
      sdk.credits.deductCredits(user, "11", { idempotencyKey: "personal:overdraw" }),
      InsufficientCreditsError,
    );
  } else if (phase === "reserve") {
    const result = await sdk.credits.reserve(user, metrics, {
      idempotencyKey: "personal:reserve",
      metadata,
    });
    assert.ok(result.leaseId);
    if (process.env.LEASE_ID) assert.equal(result.leaseId, process.env.LEASE_ID);
  } else if (phase === "settle") {
    const result = await sdk.credits.settle(user, process.env.LEASE_ID, metrics, {
      idempotencyKey: "personal:settle",
      metadata,
    });
    assert.equal(result.idempotent, replay);
  } else if (phase === "record") {
    const result = await sdk.credits.recordUsage(user, metrics, {
      idempotencyKey: "personal:record",
      metadata,
    });
    assert.equal(result.idempotent, replay);
  } else {
    const invoke = () =>
      sdk.credits.deduct(user, metrics, { idempotencyKey: "personal:debit", metadata });
    if (phase === "conflict") await assert.rejects(invoke, IdempotencyConflictError);
    else {
      const result = await invoke();
      assert.equal(result.idempotent, replay);
      assert.equal(result.amount.toString(), "1");
    }
  }
} finally {
  await store.close();
}

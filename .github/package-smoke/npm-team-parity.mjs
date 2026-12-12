import assert from "node:assert/strict";
import {
  Bursar,
  PostgresStore,
  IdempotencyConflictError,
  OperationNotAllowedError,
} from "@zonastery/bursar";

const store = new PostgresStore({
  postgres: process.env.DATABASE_URL,
  tenantId: process.env.BURSAR_TENANT_ID,
  providerEnvironment: "test",
});
const sdk = new Bursar({ creditStore: store });
try {
  await sdk.catalog.load();
  const phase = process.env.PARITY_PHASE;
  const metrics = {
    operation: phase === "conflict_operation" ? "completion_alternate" : "completion",
    measures: {
      tokens: phase === "paid" ? 1 : 0,
      large: "9007199254740993.000",
      fraction: phase === "conflict" ? "1.24" : "1.2300",
    },
    dimensions: { enabled: true },
  };
  const key =
    phase === "paid"
      ? "parity:paid"
      : phase === "denied"
        ? "parity:denied"
        : phase === "jsfree"
          ? "parity:js-free"
          : "parity:free";
  const invoke = () =>
    sdk.credits.deductTeam(
      process.env.TEAM_ID,
      phase === "conflict_member" ? process.env.OTHER_MEMBER_ID : process.env.MEMBER_ID,
      metrics,
      {
        idempotencyKey: key,
        metadata: {
          traceId: "0123456789abcdef0123456789abcdef",
          spanId: "0123456789abcdef",
          providerRequestId: "request",
          referenceType: "job",
          referenceId: "42",
          nullable: null,
          nested: { value: null },
          breakdown_total: "spoof",
          idempotencyKey: "spoof",
        },
      },
    );
  if (phase.startsWith("conflict")) await assert.rejects(invoke, IdempotencyConflictError);
  else if (phase === "denied") await assert.rejects(invoke, OperationNotAllowedError);
  else {
    const result = await invoke();
    assert.equal(result.idempotent, process.env.EXPECT_REPLAY === "1");
    assert.equal(result.amount.toString(), phase === "paid" ? "1" : "0");
    assert.equal(result.teamBalanceAfter.toString(), phase === "paid" ? "4" : "5");
  }
} finally {
  await store.close();
}

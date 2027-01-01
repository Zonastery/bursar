import assert from "node:assert/strict";
import { Bursar, PostgresStore } from "@zonastery/bursar";

const tenantId = "00000000-0000-4000-8000-000000000201";
const subjectId = "00000000-0000-4000-8000-000000000212";
const store = new PostgresStore({
  postgres: process.env.DATABASE_URL,
  tenantId,
  providerEnvironment: "test",
  applicationName: "bursar-npm-package-smoke",
});

try {
  assert.equal((await store.getActiveCatalog())?.version, 1);
  const sdk = new Bursar({ creditStore: store });
  const first = await sdk.credits.addCredits(subjectId, "11", {
    type: "purchase",
    idempotencyKey: "package-smoke:npm:grant",
  });
  const replay = await sdk.credits.addCredits(subjectId, "11", {
    type: "purchase",
    idempotencyKey: "package-smoke:npm:grant",
  });
  assert.equal(replay.entryId, first.entryId);
  assert.equal((await sdk.credits.getBalance(subjectId)).balance.toString(), "11");
} finally {
  await store.close();
}

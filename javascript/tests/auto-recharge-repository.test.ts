import { describe, expect, it, vi } from "vitest";
import { BillingAutoRechargeRepository } from "../src/billing/postgres/repositories/auto-recharge.js";

describe("auto-recharge attempt updates", () => {
  it.each(["processing", "succeeded", "failed"] as const)(
    "persists new details for a repeated %s state",
    async (state) => {
      const query = vi
        .fn()
        .mockResolvedValueOnce([{ state }])
        .mockResolvedValueOnce([{ advanced: true }]);
      const repository = new BillingAutoRechargeRepository(query);
      await repository.updateAttempt({ id: "attempt", state, providerAttemptId: "payment" });
      expect(query).toHaveBeenCalledTimes(2);
      expect(query.mock.calls[1]?.[1]).toEqual(["attempt", state, "payment", null, null, "{}"]);
    },
  );
});

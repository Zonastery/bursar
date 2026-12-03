import { describe, expect, it, vi } from "vitest";
import { BillingAutoRechargeRepository } from "../src/billing/postgres/repositories/auto-recharge.js";

describe("auto-recharge attempt updates", () => {
  it("allows a verified success to correct an earlier failure", async () => {
    const query = vi
      .fn()
      .mockResolvedValueOnce([{ state: "failed" }])
      .mockResolvedValueOnce([{ advanced: true }]);
    const repository = new BillingAutoRechargeRepository(query);
    await repository.updateAttempt({
      id: "attempt",
      state: "succeeded",
      providerAttemptId: "payment",
    });
    expect(query.mock.calls[1]?.[1]).toEqual(["attempt", "succeeded", "payment", null, null, "{}"]);
  });

  it("ignores a late failure for a settled, matching payment", async () => {
    const query = vi.fn().mockResolvedValue([
      {
        id: "00000000-0000-0000-0000-000000000001",
        subject_id: "00000000-0000-0000-0000-000000000002",
        provider: "stripe",
        idempotency_key: "key",
        provider_attempt_id: "payment",
        topup_id: "00000000-0000-0000-0000-000000000003",
        quantity: 1,
        state: "succeeded",
        window_start: "2026-01-01T00:00:00Z",
        window_end: "2026-02-01T00:00:00Z",
        quoted_amount_minor: null,
        currency: null,
        failure_code: null,
        failure_message: null,
        metadata: {},
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
      },
    ]);
    const repository = new BillingAutoRechargeRepository(query);
    await expect(
      repository.updateAttemptByProviderPayment({
        provider: "stripe",
        providerPaymentId: "payment",
        state: "failed",
        expectedAttemptId: "00000000-0000-0000-0000-000000000001",
        expectedUserId: "00000000-0000-0000-0000-000000000002",
      }),
    ).resolves.toBe(true);
    expect(query).toHaveBeenCalledOnce();
  });

  it.each(["processing", "succeeded", "failed"] as const)(
    "persists new details for a repeated %s state",
    async (state) => {
      const query = vi
        .fn()
        .mockResolvedValueOnce([{ state }])
        .mockResolvedValueOnce([{ advanced: true }]);
      const repository = new BillingAutoRechargeRepository(query);
      await repository.updateAttempt({
        id: "attempt",
        state,
        providerAttemptId: "payment",
      });
      expect(query).toHaveBeenCalledTimes(2);
      expect(query.mock.calls[1]?.[1]).toEqual(["attempt", state, "payment", null, null, "{}"]);
    },
  );
});

import { describe, expect, it, vi } from "vitest";
import { BillingAutoRechargeRepository } from "../src/billing/postgres/repositories/auto-recharge.js";

const attemptId = "00000000-0000-0000-0000-000000000001";
const userId = "00000000-0000-0000-0000-000000000002";

describe("auto-recharge database RPCs", () => {
  it("binds attempt transitions to the subject and preserves the provider ID", async () => {
    const query = vi.fn().mockResolvedValue([{ updated: true }]);
    await expect(
      new BillingAutoRechargeRepository(query).updateAttempt({
        userId,
        id: attemptId,
        state: "failed",
        providerAttemptId: "payment",
        failureCode: "declined",
        failureMessage: "  denied  ",
      }),
    ).resolves.toBe(true);
    expect(query).toHaveBeenCalledWith(expect.stringContaining("advance_auto_recharge_attempt"), [
      userId,
      attemptId,
      "failed",
      "payment",
      "declined",
      "denied",
    ]);
  });
  it("validates decisions and enrollment outcomes", async () => {
    const query = vi
      .fn()
      .mockResolvedValueOnce([{ decision: "due" }])
      .mockResolvedValueOnce([{ outcome: "out_of_range" }])
      .mockResolvedValueOnce([{ decision: "invalid" }]);
    const repo = new BillingAutoRechargeRepository(query);
    await expect(repo.decision(userId)).resolves.toBe("due");
    await expect(repo.enable(userId, "stripe", null, null, null)).resolves.toBe("out_of_range");
    await expect(repo.decision(userId)).rejects.toThrow();
  });
  it("parses status and claimed rows", async () => {
    const query = vi
      .fn()
      .mockResolvedValueOnce([
        {
          enabled: true,
          state: "paused",
          decision: "terms_changed",
          provider: "stripe",
          provider_product_id: "price",
          threshold: "12.5",
          topup_key: "small",
          quantity: 1,
          max_recharges: 3,
          window_start: new Date("2026-01-01Z"),
          window_end: new Date("2026-02-01Z"),
          recharges_in_window: 2,
          paused_reason: null,
          pending_attempt_id: attemptId,
        },
      ])
      .mockResolvedValueOnce([
        {
          id: attemptId,
          subject_id: userId,
          provider: "stripe",
          provider_product_id: "price",
          quantity: 1,
          quoted_amount_minor: "500",
          tax_behavior: "unspecified",
          currency: "USD",
        },
      ]);
    const repo = new BillingAutoRechargeRepository(query);
    const status = await repo.status(userId, "stripe");
    expect(status?.thresholdCredits.toString()).toBe("12.5");
    expect(status).toMatchObject({ suspendedReason: "terms_changed", pendingAttemptId: attemptId });
    await expect(repo.claimAttempt(userId)).resolves.toMatchObject({
      id: attemptId,
      userId,
      providerProductId: "price",
      quotedAmountMinor: 500,
      taxBehavior: "unspecified",
    });
  });
});

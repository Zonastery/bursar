import { describe, expect, it, vi } from "vitest";
import { BillingAutoRechargeRepository } from "../src/billing/postgres/repositories/auto-recharge.js";
import { StoreError } from "../src/errors.js";

const attemptId = "00000000-0000-0000-0000-000000000001";
const userId = "00000000-0000-0000-0000-000000000002";
const payment = {
  provider: "stripe",
  providerPaymentId: "payment",
  state: "failed",
} as const;

describe("auto-recharge attempt updates", () => {
  it.each(["processing", "succeeded", "failed"] as const)(
    "requests %s and its details in one atomic operation",
    async (state) => {
      const query = vi.fn().mockResolvedValue([{ outcome: "advanced" }]);
      await new BillingAutoRechargeRepository(query).updateAttempt({
        id: attemptId,
        state,
        providerAttemptId: "payment",
        metadata: { retry: 1 },
      });
      expect(query).toHaveBeenCalledOnce();
      expect(query).toHaveBeenCalledWith(expect.stringContaining("advance_auto_recharge_attempt"), [
        attemptId,
        state,
        "payment",
        null,
        null,
        '{"retry":1}',
      ]);
    },
  );

  it("checks provider, payment, attempt and subject in the same mutation", async () => {
    const query = vi.fn().mockResolvedValue([{ outcome: "advanced" }]);
    const repository = new BillingAutoRechargeRepository(query);
    await expect(
      repository.updateAttemptByProviderPayment({
        ...payment,
        expectedAttemptId: attemptId,
        expectedUserId: userId,
        failureCode: "declined",
        failureMessage: "  denied  ",
      }),
    ).resolves.toBe(true);
    expect(query).toHaveBeenCalledOnce();
    expect(query).toHaveBeenCalledWith(expect.stringContaining("advance_auto_recharge_attempt"), [
      null,
      "failed",
      "payment",
      "declined",
      "denied",
      "{}",
      "stripe",
      attemptId,
      userId,
    ]);
  });

  it("returns false for an unmatched payment but throws for a missing internal ID", async () => {
    const query = vi.fn().mockResolvedValue([{ outcome: "not_found" }]);
    const repository = new BillingAutoRechargeRepository(query);
    await expect(repository.updateAttemptByProviderPayment(payment)).resolves.toBe(false);
    expect(query.mock.calls[0]?.[1]).toEqual([
      null,
      "failed",
      "payment",
      null,
      null,
      "{}",
      "stripe",
      null,
      null,
    ]);
    await expect(repository.updateAttempt({ id: attemptId, state: "failed" })).rejects.toThrow(
      /attempt not found/,
    );
  });

  it("throws on a rejected transition for either lookup", async () => {
    const query = vi.fn().mockResolvedValue([{ outcome: "rejected" }]);
    const repository = new BillingAutoRechargeRepository(query);
    await expect(repository.updateAttempt({ id: attemptId, state: "failed" })).rejects.toThrow(
      /transition rejected/,
    );
    await expect(repository.updateAttemptByProviderPayment(payment)).rejects.toThrow(
      /transition rejected/,
    );
  });

  it("marks malformed or ambiguous mutation results as indeterminate", async () => {
    for (const rows of [
      [],
      [{}],
      [{ outcome: true }],
      [{ outcome: "unknown" }],
      [{ outcome: "advanced" }, { outcome: "advanced" }],
    ]) {
      const repository = new BillingAutoRechargeRepository(vi.fn().mockResolvedValue(rows));
      await expect(repository.updateAttemptByProviderPayment(payment)).rejects.toMatchObject({
        name: StoreError.name,
        indeterminate: true,
      });
    }
  });
});

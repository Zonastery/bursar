import { describe, expect, it, vi } from "vitest";
import {
  FeatureNotEntitledError,
  InsufficientCreditsError,
  OperationCancelledError,
  OperationNotAllowedError,
  QuotaExceededError,
  StoreError,
  chargeFixedJob,
  admitFixedJob,
  findFixedJobCharge,
  refundFixedJob,
  isDefiniteFixedJobDenial,
  type FixedJobCredits,
} from "../src/index.js";
import { raiseDeductError } from "../src/credits/service-errors.js";
import Decimal from "decimal.js";

function fixture() {
  const credits = {
    deductFlatJob: vi.fn(),
    getOperationReceipt: vi.fn(),
    reverseUsageCharge: vi.fn(),
  };
  // SAFETY: The mocked methods implement the fixed-job calls exercised by each test.
  return { credits, api: credits as FixedJobCredits };
}

describe("fixed job workflow", () => {
  it("prepares a fresh job and charges exactly once without lookup", async () => {
    const find = vi.fn();
    const prepare = vi.fn().mockResolvedValue("input");
    const charge = vi.fn().mockResolvedValue({ usageChargeId: "c", status: "recorded" });
    await expect(admitFixedJob({ resume: false, find, prepare, charge })).resolves.toEqual({
      status: "recorded",
      charge: { usageChargeId: "c", status: "recorded" },
      prepared: "input",
    });
    expect(find).not.toHaveBeenCalled();
    expect(prepare).toHaveBeenCalledWith(null);
    expect(charge).toHaveBeenCalledOnce();
  });
  it("reuses a recovered charge after preparation without charging again", async () => {
    const receipt = { usageChargeId: "c", status: "recorded" } as const;
    const find = vi.fn().mockResolvedValue(receipt);
    const prepare = vi.fn().mockResolvedValue("input");
    const charge = vi.fn();
    await expect(admitFixedJob({ resume: true, find, prepare, charge })).resolves.toEqual({
      status: "recorded",
      charge: receipt,
      prepared: "input",
    });
    expect(prepare).toHaveBeenCalledWith(receipt);
    expect(charge).not.toHaveBeenCalled();
  });
  it("does not prepare or charge when a recovered receipt is reversed", async () => {
    const receipt = { usageChargeId: "c", status: "reversed" } as const;
    const prepare = vi.fn();
    const charge = vi.fn();
    await expect(
      admitFixedJob({ resume: true, find: async () => receipt, prepare, charge }),
    ).resolves.toEqual({ status: "reversed", charge: receipt });
    expect(prepare).not.toHaveBeenCalled();
    expect(charge).not.toHaveBeenCalled();
  });
  it("returns a reversed charge and does not expose prepared work", async () => {
    const receipt = { usageChargeId: "c", status: "reversed" } as const;
    await expect(
      admitFixedJob({
        resume: true,
        find: async () => null,
        prepare: async () => "input",
        charge: async () => receipt,
      }),
    ).resolves.toEqual({ status: "reversed", charge: receipt });
  });
  it("propagates ambiguous lookup and preparation cancellation without charging", async () => {
    const prepare = vi.fn();
    const charge = vi.fn();
    await expect(
      admitFixedJob({
        resume: true,
        find: async () => {
          throw new Error("unknown");
        },
        prepare,
        charge,
      }),
    ).rejects.toThrow("unknown");
    expect(prepare).not.toHaveBeenCalled();
    await expect(
      admitFixedJob({
        resume: false,
        find: vi.fn(),
        prepare: async () => {
          throw new OperationCancelledError("cancelled");
        },
        charge,
      }),
    ).rejects.toThrow("cancelled");
    expect(charge).not.toHaveBeenCalled();
  });
  it("propagates a cancelled charge without exposing prepared work", async () => {
    await expect(
      admitFixedJob({
        resume: true,
        find: async () => null,
        prepare: async () => "input",
        charge: async () => {
          throw new OperationCancelledError("fenced");
        },
      }),
    ).rejects.toThrow(OperationCancelledError);
  });
  it("preserves the stable key, feature and allowance-only receipt", async () => {
    const { credits, api } = fixture();
    credits.deductFlatJob.mockResolvedValue({ usageChargeId: "charge-1", entryId: null });
    credits.getOperationReceipt.mockResolvedValue({
      operation: "import",
      usageChargeId: "charge-1",
      status: "recorded",
    });
    await expect(chargeFixedJob(api, "user", "import", "op-1", "feature")).resolves.toEqual({
      usageChargeId: "charge-1",
      status: "recorded",
    });
    expect(credits.deductFlatJob).toHaveBeenCalledWith("user", "import", {
      idempotencyKey: "op-1",
      metadata: { referenceType: "job", referenceId: "op-1" },
      feature: "feature",
    });
  });
  it("returns reversed on a replay of a refunded charge", async () => {
    const { credits, api } = fixture();
    credits.deductFlatJob.mockResolvedValue({ usageChargeId: "c" });
    credits.getOperationReceipt.mockResolvedValue({
      operation: "import",
      usageChargeId: "c",
      status: "reversed",
    });
    await expect(chargeFixedJob(api, "user", "import", "op")).resolves.toEqual({
      usageChargeId: "c",
      status: "reversed",
    });
  });
  it("fails closed if the post-charge receipt is missing or mismatched", async () => {
    const { credits, api } = fixture();
    credits.deductFlatJob.mockResolvedValue({ usageChargeId: "c" });
    credits.getOperationReceipt.mockResolvedValue(null);
    await expect(chargeFixedJob(api, "user", "import", "op")).rejects.toThrow(StoreError);
    credits.getOperationReceipt.mockResolvedValue({
      operation: "import",
      usageChargeId: "other",
      status: "recorded",
    });
    await expect(chargeFixedJob(api, "user", "import", "op")).rejects.toThrow(StoreError);
  });
  it("fails closed when a successful debit has no receipt", async () => {
    const { credits, api } = fixture();
    credits.deductFlatJob.mockResolvedValue({ usageChargeId: null });
    await expect(chargeFixedJob(api, "user", "import", "op")).rejects.toThrow(StoreError);
  });
  it("reconciles missing, recorded and reversed receipts with the exact key", async () => {
    const { credits, api } = fixture();
    credits.getOperationReceipt
      .mockResolvedValueOnce(null)
      .mockResolvedValueOnce({ operation: "import", usageChargeId: "c", status: "recorded" })
      .mockResolvedValueOnce({ operation: "import", usageChargeId: "c", status: "reversed" });
    await expect(findFixedJobCharge(api, "user", "import", "op")).resolves.toBeNull();
    await expect(findFixedJobCharge(api, "user", "import", "op")).resolves.toEqual({
      usageChargeId: "c",
      status: "recorded",
    });
    await expect(findFixedJobCharge(api, "user", "import", "op")).resolves.toEqual({
      usageChargeId: "c",
      status: "reversed",
    });
    expect(credits.getOperationReceipt).toHaveBeenCalledWith("user", "op", "charge");
  });
  it.each([
    { operation: "other", usageChargeId: "c", status: "recorded" },
    { operation: "import", usageChargeId: null, status: "recorded" },
    { operation: "import", usageChargeId: "c", status: "unknown" },
  ])("rejects an invalid receipt", async (receipt) => {
    const { credits, api } = fixture();
    credits.getOperationReceipt.mockResolvedValue(receipt);
    await expect(findFixedJobCharge(api, "user", "import", "op")).rejects.toThrow(StoreError);
  });
  it("reuses the refund key and reason and propagates uncertain outcomes", async () => {
    const { credits, api } = fixture();
    credits.reverseUsageCharge
      .mockResolvedValueOnce({})
      .mockRejectedValueOnce(new Error("unknown"));
    await refundFixedJob(api, "user", "c", "rejected");
    await expect(refundFixedJob(api, "user", "c", "rejected")).rejects.toThrow("unknown");
    expect(credits.reverseUsageCharge).toHaveBeenNthCalledWith(1, "user", "c", {
      reason: "rejected",
      idempotencyKey: "fixed-job:c:refund",
    });
    expect(credits.reverseUsageCharge).toHaveBeenNthCalledWith(2, "user", "c", {
      reason: "rejected",
      idempotencyKey: "fixed-job:c:refund",
    });
  });
  it("recognizes only definite typed denials, including cancellation", () => {
    for (const error of [
      new InsufficientCreditsError(""),
      new FeatureNotEntitledError(""),
      new QuotaExceededError(""),
      new OperationNotAllowedError(""),
      new OperationCancelledError(""),
    ]) {
      expect(isDefiniteFixedJobDenial(error)).toBe(true);
    }
    expect(isDefiniteFixedJobDenial(new StoreError("unknown"))).toBe(false);
    expect(isDefiniteFixedJobDenial(new Error("network"))).toBe(false);
    expect(() => raiseDeductError("operation_cancelled", "user", new Decimal(50))).toThrow(
      OperationCancelledError,
    );
  });
});

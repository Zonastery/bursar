import { Decimal } from "decimal.js";
import { describe, expect, it, vi } from "vitest";

import { LowBalanceMonitor } from "../src/credits/low-balance-monitor.js";
import { noopLogger } from "../src/shared/logger.js";

describe("LowBalanceMonitor", () => {
  it("uses committed crossings rather than local history", async () => {
    const emit = vi.fn();
    const monitor = new LowBalanceMonitor({ thresholds: ["10", "5"] }, emit, noopLogger);
    await monitor.signalCrossing("user", new Decimal(9), new Decimal(8));
    expect(emit).not.toHaveBeenCalled();
    await monitor.signalCrossing("user", new Decimal(11), new Decimal(4));
    await monitor.signalCrossing("user", new Decimal(11), new Decimal(9));
    expect(emit).toHaveBeenCalledTimes(2);
    expect(emit.mock.calls[0]?.[2].threshold.toString()).toBe("5");
  });

  it("uses the net balance debit after allowance and suppresses replays", async () => {
    const emit = vi.fn();
    const monitor = new LowBalanceMonitor({ thresholds: ["10"] }, emit, noopLogger);
    const result = {
      error: null,
      userId: "user",
      entryId: "entry",
      usageChargeId: "usage",
      amount: new Decimal(0),
      allowanceConsumed: new Decimal(5),
      balanceAfter: new Decimal(9),
      idempotent: false,
      bucketBreakdown: null,
    } as const;
    await monitor.afterCharge("user", result);
    expect(emit).not.toHaveBeenCalled();
    await monitor.afterCharge("user", {
      ...result,
      amount: new Decimal(2),
      allowanceConsumed: new Decimal(3),
    });
    await monitor.afterCharge("user", {
      ...result,
      amount: new Decimal(2),
      allowanceConsumed: new Decimal(3),
      idempotent: true,
    });
    expect(emit).toHaveBeenCalledTimes(1);
  });
});

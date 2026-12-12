import { Decimal } from "decimal.js";

import type { NormalizedLogger } from "../shared/logger.js";
import type { StructuredObject } from "../shared/json.js";
import type { CreditEvent, CreditEventType } from "./events.js";
import type { DeductionSuccess } from "./types/index.js";
import type { LowBalanceConfig } from "./service-types.js";
import { toDecimal } from "./amount.js";

type EmitCreditEvent = (type: CreditEventType, userId: string, data?: StructuredObject) => void;

/**
 * Emits notifications from committed balance changes without per-user state.
 */
export class LowBalanceMonitor {
  private readonly thresholds: Decimal[];
  private readonly handler: ((event: CreditEvent) => void | Promise<void>) | null;

  constructor(
    config: LowBalanceConfig | null | undefined,
    private readonly emit: EmitCreditEvent,
    private readonly logger: NormalizedLogger,
  ) {
    this.thresholds = config?.thresholds?.length
      ? config.thresholds.map(toDecimal).sort((left, right) => left.comparedTo(right))
      : [new Decimal(0)];
    this.handler = config?.onTrigger ?? null;
  }

  async afterCharge(userId: string, result: DeductionSuccess): Promise<void> {
    if (result.idempotent) return;
    if (result.balanceAfter.lt(0)) {
      this.emit("credits.overdraft", userId, {
        balance: result.balanceAfter,
        amount: result.amount,
      });
    }
    await this.signalCrossing(userId, result.balanceAfter.plus(result.amount), result.balanceAfter);
  }

  async signalCrossing(
    userId: string,
    balanceBefore: Decimal,
    balanceAfter: Decimal,
    context?: StructuredObject,
  ): Promise<void> {
    const lowest = this.thresholds.find(
      (threshold) => balanceBefore.gt(threshold) && balanceAfter.lte(threshold),
    );
    if (lowest) await this.fire(userId, balanceAfter, lowest, context);
  }

  private async fire(
    userId: string,
    balance: Decimal,
    threshold: Decimal,
    context?: StructuredObject,
  ): Promise<void> {
    const data = { ...context, balance, threshold };
    this.emit("credits.low_balance", userId, data);
    if (!this.handler) return;

    try {
      await this.handler({
        type: "credits.low_balance",
        timestamp: new Date(),
        userId,
        data,
      });
    } catch (error) {
      this.logger.error("[CreditsService] onLowBalance handler failed", {
        userId,
        error: error instanceof Error ? error.message : String(error),
      });
    }
  }
}

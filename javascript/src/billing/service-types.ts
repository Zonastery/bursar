import type { Logger } from "../shared/logger.js";
import type { SetUserPlanResult, UnsetUserPlanResult } from "../credits/types/index.js";
import type { BillingEventHandler, BillingEventType } from "./types/index.js";

export interface BillingServiceOptions {
  provisioning?: BillingProvisioningPort | null;
  /**
   * Receives subscription.created and checkout.completed even when stale.
   * Other events marked stale do not reach their callbacks.
   */
  eventHandlers?: Partial<Record<BillingEventType, BillingEventHandler>>;
  autoSelectEntitlementSource?: boolean;
  logger?: Logger | null;
}

/**
 * The narrow credit capability billing may request during subscription
 * provisioning. Billing does not depend on the full credit service.
 */
export interface BillingProvisioningPort {
  getUserPlan(userId: string): Promise<{ planAssignedAt?: Date | string | null } | null>;
  setUserPlan(
    userId: string,
    planKey: string,
    planAssignedAt?: Date | null,
  ): Promise<SetUserPlanResult>;
  unsetUserPlan(userId: string): Promise<UnsetUserPlanResult>;
}

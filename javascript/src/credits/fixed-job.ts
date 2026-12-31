import {
  FeatureNotEntitledError,
  InsufficientCreditsError,
  OperationNotAllowedError,
  OperationCancelledError,
  QuotaExceededError,
  StoreError,
} from "../errors.js";
import type { CreditsService } from "./service.js";

/** The durable receipt identifies the reversible usage charge, including allowance-only charges. */
export interface FixedJobCharge {
  usageChargeId: string;
  status: "recorded" | "reversed";
}

export type FixedJobCredits = Pick<
  CreditsService,
  "deductFlatJob" | "getOperationReceipt" | "reverseUsageCharge"
>;

/** Known admission rejections cannot have committed a first charge. */
export function isDefiniteFixedJobDenial(error: unknown): boolean {
  return (
    error instanceof InsufficientCreditsError ||
    error instanceof FeatureNotEntitledError ||
    error instanceof OperationNotAllowedError ||
    error instanceof OperationCancelledError ||
    error instanceof QuotaExceededError
  );
}

/** Reconcile an ambiguous charge using the exact original operation key. */
export async function findFixedJobCharge(
  credits: FixedJobCredits,
  userId: string,
  operation: string,
  operationKey: string,
): Promise<FixedJobCharge | null> {
  const receipt = await credits.getOperationReceipt(userId, operationKey, "charge");
  if (!receipt) return null;
  if (receipt.operation !== operation || !receipt.usageChargeId) {
    throw new StoreError("Fixed operation receipt does not match its job");
  }
  if (receipt.status !== "recorded" && receipt.status !== "reversed") {
    throw new StoreError("Fixed operation receipt has an unexpected status");
  }
  return { usageChargeId: receipt.usageChargeId, status: receipt.status };
}

/** Post one idempotent fixed-price job and return its reversible usage receipt. */
export async function chargeFixedJob(
  credits: FixedJobCredits,
  userId: string,
  operation: string,
  operationKey: string,
  feature?: string,
): Promise<FixedJobCharge> {
  const charge = await credits.deductFlatJob(userId, operation, {
    idempotencyKey: operationKey,
    metadata: { referenceType: "job", referenceId: operationKey },
    feature,
  });
  if (!charge.usageChargeId) throw new StoreError("Fixed charge is missing its usage receipt");
  const receipt = await findFixedJobCharge(credits, userId, operation, operationKey);
  if (!receipt || receipt.usageChargeId !== charge.usageChargeId) {
    throw new StoreError("Fixed charge receipt is missing or mismatched");
  }
  return receipt;
}

/** Reverse a charge idempotently; callers must reuse the same reason on retries. */
export async function refundFixedJob(
  credits: FixedJobCredits,
  userId: string,
  usageChargeId: string,
  reason: string,
): Promise<void> {
  await credits.reverseUsageCharge(userId, usageChargeId, {
    reason,
    idempotencyKey: `fixed-job:${usageChargeId}:refund`,
  });
}

/** Reconcile a previous attempt before preparing work or creating a new charge. */
export async function admitFixedJob<T>(options: {
  resume: boolean;
  find: () => Promise<FixedJobCharge | null>;
  prepare: (existing: FixedJobCharge | null) => Promise<T>;
  charge: () => Promise<FixedJobCharge>;
}): Promise<
  | { status: "reversed"; charge: FixedJobCharge }
  | { status: "recorded"; charge: FixedJobCharge; prepared: T }
> {
  const existing = options.resume ? await options.find() : null;
  if (existing?.status === "reversed") return { status: "reversed", charge: existing };
  const prepared = await options.prepare(existing);
  const charge = existing ?? (await options.charge());
  if (charge.status === "reversed") return { status: "reversed", charge };
  return { status: "recorded", charge, prepared };
}

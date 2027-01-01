import { Decimal } from "decimal.js";

import {
  ConcurrencyLimitError,
  CreditError,
  ConfigError,
  FeatureNotEntitledError,
  IdempotencyConflictError,
  InsufficientCreditsError,
  LeaseExpiredError,
  LeaseNotFoundError,
  LeaseSettledError,
  OperationNotAllowedError,
  QuotaExceededError,
} from "../errors.js";

export function raiseOperationError(error: string, userId: string, amount: Decimal | null): never {
  switch (error) {
    case "idempotency_conflict":
      throw new IdempotencyConflictError(
        `Idempotency key conflicts with a prior request. user=${userId}`,
      );
    case "concurrency_limit":
      throw new ConcurrencyLimitError(`Concurrency limit reached. user=${userId}`);
    case "quota_exceeded":
      throw new QuotaExceededError(`Usage quota exceeded. user=${userId}`);
    case "feature_not_entitled":
      throw new FeatureNotEntitledError(`Feature not entitled. user=${userId}`);
    case "operation_not_allowed":
      throw new OperationNotAllowedError(`Operation is not allowed. user=${userId}`);
    case "insufficient_credits":
      throw new InsufficientCreditsError(
        `Insufficient credits. user=${userId}, requested=${amount}`,
      );
    case "expired_lease":
      throw new LeaseExpiredError(`Lease expired. user=${userId}`);
    case "missing_lease":
      throw new LeaseNotFoundError(`Lease not found. user=${userId}`);
    case "released_lease":
      throw new LeaseNotFoundError(`Lease is already finalized. user=${userId}`);
    case "settled_lease":
      throw new LeaseSettledError(`Lease already settled. user=${userId}`);
    case "missing_quota_measure":
      throw new ConfigError(`Invalid quota measures for user ${userId}: ${error}`);
    case "invalid_request":
      throw new RangeError(`Invalid amount: ${amount}`);
    default:
      throw new CreditError(`Operation failed: ${error}. user=${userId}`);
  }
}

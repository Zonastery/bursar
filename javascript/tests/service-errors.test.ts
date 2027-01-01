import { Decimal } from "decimal.js";
import { describe, expect, it } from "vitest";
import { raiseOperationError } from "../src/credits/service-errors.js";
import {
  ConcurrencyLimitError,
  ConfigError,
  CreditError,
  FeatureNotEntitledError,
  IdempotencyConflictError,
  InsufficientCreditsError,
  LeaseExpiredError,
  LeaseNotFoundError,
  LeaseSettledError,
  OperationNotAllowedError,
  QuotaExceededError,
} from "../src/errors.js";

describe("operation error mapping", () => {
  it.each([
    ["idempotency_conflict", IdempotencyConflictError],
    ["concurrency_limit", ConcurrencyLimitError],
    ["quota_exceeded", QuotaExceededError],
    ["feature_not_entitled", FeatureNotEntitledError],
    ["operation_not_allowed", OperationNotAllowedError],
    ["insufficient_credits", InsufficientCreditsError],
    ["expired_lease", LeaseExpiredError],
    ["missing_lease", LeaseNotFoundError],
    ["released_lease", LeaseNotFoundError],
    ["settled_lease", LeaseSettledError],
    ["missing_quota_measure", ConfigError],
    ["invalid_request", RangeError],
    ["unexpected_store_code", CreditError],
  ])("maps %s", (code, type) => {
    expect(() => raiseOperationError(code, "user-1", new Decimal(5))).toThrow(type);
  });
});

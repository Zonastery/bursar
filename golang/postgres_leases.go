package bursar

import (
	"context"
	"fmt"
	"time"
)

// CreateLease atomically reserves an amount through the database admission
// RPC and returns the available balance and total held after admission.
func (s *PostgresStore) CreateLease(ctx context.Context, userID string, amount Amount, operationType string, options CreateLeaseOptions) (result LeaseResult, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	operationType, err = requireText(operationType, "operation type")
	if err != nil {
		return result, err
	}
	if _, err = requireNonNegativeAmount(amount, "reserve"); err != nil {
		return result, err
	}
	idempotencyKey, err := requireStableKey(options.IdempotencyKey, "reserve idempotency key")
	if err != nil {
		return result, err
	}
	mode, err := requireBillingMode(options.BillingMode)
	if err != nil {
		return result, err
	}
	ttl := options.TTL
	if ttl == 0 {
		ttl = defaultLeaseTTL
	}
	if ttl, err = requirePositiveDuration(ttl, "lease TTL"); err != nil {
		return result, err
	}
	if options.MaxConcurrent != nil && *options.MaxConcurrent < 1 {
		return result, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "max concurrent leases must be positive")
	}
	if mode == BillingModeStrict && options.Floor.IsNegative() {
		return result, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "strict lease floor must not be negative")
	}
	if mode == BillingModeOverdraft && options.Floor.GreaterThan(DecimalZero) {
		return result, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "overdraft lease floor must not be positive")
	}
	metadataJSON, measuresJSON, dimensionsJSON, err := operationPayload(options.OperationUsageOptions, options.Metadata)
	if err != nil {
		return result, err
	}
	return rpcRow(ctx, s, "create_lease_for_operation", func(row map[string]any) (LeaseResult, error) {
		return leaseResultFromRow(userID, mode, "create_lease_for_operation", row)
	},
		userID, operationType, amountArgument(amount), idempotencyKey,
		fmt.Sprintf("%d seconds", int64(ttl/time.Second)), metadataJSON, nullableText(options.Feature), measuresJSON,
		dimensionsJSON, amountArgument(options.Floor), options.MaxConcurrent,
		expectedPlanID(options.ExpectedPricing), expectedCatalogVersion(options.ExpectedPricing),
	)
}

func leaseResultFromRow(userID string, mode BillingMode, operation string, row map[string]any) (LeaseResult, error) {
	if errorCode := optionalRowText(row, "error_code"); errorCode != "" {
		result := LeaseResult{UserID: userID, BillingMode: mode, ErrorCode: errorCode}
		if operation == "create_lease_for_operation" {
			reserved, err := optionalRowAmount(row, "reserved_amount", operation)
			if err != nil {
				return LeaseResult{}, err
			}
			result.Amount = reserved
		}
		return result, nil
	}
	status, err := requiredRowText(row, "status", operation)
	if err != nil {
		return LeaseResult{}, err
	}
	if status != "active" {
		return LeaseResult{UserID: userID, BillingMode: mode, ErrorCode: status + "_lease"}, nil
	}
	leaseID, err := requiredRowText(row, "lease_id", operation)
	if err != nil {
		return LeaseResult{}, err
	}
	reserved, err := rowAmount(row, "reserved_amount", operation)
	if err != nil {
		return LeaseResult{}, err
	}
	expiresAt, err := rowTime(row, "expires_at", operation)
	if err != nil {
		return LeaseResult{}, err
	}
	minimumBalance, err := rowAmount(row, "minimum_balance", operation)
	if err != nil {
		return LeaseResult{}, err
	}
	available, err := rowAmount(row, "available", operation)
	if err != nil {
		return LeaseResult{}, err
	}
	reservedTotal, err := rowAmount(row, "reserved_total", operation)
	if err != nil {
		return LeaseResult{}, err
	}
	mode = BillingModeStrict
	if minimumBalance.IsNegative() {
		mode = BillingModeOverdraft
	}
	return LeaseResult{
		LeaseID: leaseID, UserID: userID, Amount: creditAmountPointer(reserved),
		MinimumBalance: creditAmountPointer(minimumBalance), BillingMode: mode,
		ExpiresAt: timePointer(expiresAt), Available: available, ReservedTotal: reservedTotal,
	}, nil
}

// SettleLease atomically charges actual usage and finalizes a reservation. It
// deliberately does not clamp the amount to the original hold.
func (s *PostgresStore) SettleLease(ctx context.Context, userID, leaseID string, amount Amount, options SettleLeaseOptions) (result DeductionResult, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	leaseID, err = requireText(leaseID, "lease ID")
	if err != nil {
		return result, err
	}
	if _, err = requireNonNegativeAmount(amount, "settle"); err != nil {
		return result, err
	}
	idempotencyKey := options.IdempotencyKey
	if idempotencyKey == "" {
		idempotencyKey = "lease:" + leaseID + ":settle"
	}
	idempotencyKey, err = requireStableKey(idempotencyKey, "settle idempotency key")
	if err != nil {
		return result, err
	}
	metadataJSON, measuresJSON, dimensionsJSON, err := operationPayload(options.OperationUsageOptions, options.Metadata)
	if err != nil {
		return result, err
	}
	return rpcRow(ctx, s, "settle_lease", func(row map[string]any) (DeductionResult, error) {
		return settlementResultFromRow(userID, amount, row)
	},
		userID, leaseID, amountArgument(amount), idempotencyKey, nullableText(options.Feature),
		nullableText(options.Model), nullableText(options.Region), measuresJSON, dimensionsJSON,
		metadataJSON,
	)
}

func settlementResultFromRow(userID string, expected Amount, row map[string]any) (DeductionResult, error) {
	settled, err := rowAmount(row, "settled_amount", "settle_lease")
	if err != nil {
		return DeductionResult{}, err
	}
	if errorCode := optionalRowText(row, "error_code"); errorCode != "" {
		balanceAfter, err := optionalRowAmount(row, "balance_after", "settle_lease")
		if err != nil {
			return DeductionResult{}, err
		}
		return DeductionResult{UserID: userID, Amount: settled, BalanceAfter: balanceAfter, AllowanceConsumed: DecimalZero, ErrorCode: errorCode}, nil
	}
	if !settled.Equal(QuantizeMoney(expected)) {
		return DeductionResult{}, NewStoreError("settle_lease returned an unexpected amount", ErrorOptions{})
	}
	allowance, err := rowAmount(row, "allowance_covered", "settle_lease")
	if err != nil {
		return DeductionResult{}, err
	}
	return postedDeductionFromRow(userID, "settle_lease", row, settled.Sub(allowance), allowance)
}

// GetLeasePricingContext retrieves the immutable pricing snapshot captured at
// admission. A missing or differently owned lease returns nil.
func (s *PostgresStore) GetLeasePricingContext(ctx context.Context, userID, leaseID string) (result *LeasePricingContext, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return nil, err
	}
	leaseID, err = requireText(leaseID, "lease ID")
	if err != nil {
		return nil, err
	}
	return rpcOptionalRow(ctx, s, "get_credit_lease_pricing_context", leasePricingContextFromRow, userID, leaseID)
}

func leasePricingContextFromRow(row map[string]any) (*LeasePricingContext, error) {
	if row == nil {
		return nil, nil
	}
	version, err := rowInt(row, "catalog_revision_no", "get_credit_lease_pricing_context")
	if err != nil {
		return nil, err
	}
	return &LeasePricingContext{OperationType: optionalRowText(row, "operation"), CatalogVersion: version, PlanID: optionalRowText(row, "plan_id"), PlanKey: optionalRowText(row, "plan_key"), RateCard: optionalRowText(row, "rate_card")}, nil
}

// ReleaseLease releases an active or expired lease without a debit. It is safe
// to repeat after finalized or missing leases.
func (s *PostgresStore) ReleaseLease(ctx context.Context, userID, leaseID string) (result ReleaseResult, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	leaseID, err = requireText(leaseID, "lease ID")
	if err != nil {
		return result, err
	}
	return rpcRow(ctx, s, "change_lease", func(row map[string]any) (ReleaseResult, error) {
		return releaseResultFromRow(userID, leaseID, row)
	}, userID, leaseID, "release")
}

func releaseResultFromRow(userID, leaseID string, row map[string]any) (ReleaseResult, error) {
	status, err := requiredRowText(row, "status", "change_lease")
	if err != nil {
		return ReleaseResult{}, err
	}
	if row["error_code"] != nil {
		if optionalRowText(row, "error_code") != "missing_lease" {
			return ReleaseResult{}, NewStoreError("change_lease returned an invalid release outcome", ErrorOptions{})
		}
		return ReleaseResult{LeaseID: leaseID, UserID: userID, Reason: "missing_lease"}, nil
	}
	switch status {
	case "released":
		return ReleaseResult{LeaseID: leaseID, UserID: userID, Released: true}, nil
	case "active", "settling", "settled", "expired":
		return ReleaseResult{LeaseID: leaseID, UserID: userID, Reason: status}, nil
	default:
		return ReleaseResult{}, NewStoreError("change_lease returned an invalid lease status", ErrorOptions{})
	}
}

// RenewLease extends an active lease without changing its policy snapshot.
func (s *PostgresStore) RenewLease(ctx context.Context, userID, leaseID string, ttl time.Duration) (result LeaseResult, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	leaseID, err = requireText(leaseID, "lease ID")
	if err != nil {
		return result, err
	}
	if ttl, err = requirePositiveDuration(ttl, "lease TTL"); err != nil {
		return result, err
	}
	return rpcRow(ctx, s, "change_lease", func(row map[string]any) (LeaseResult, error) {
		return leaseResultFromRow(userID, "", "change_lease", row)
	}, userID, leaseID, "renew", fmt.Sprintf("%d seconds", int64(ttl/time.Second)))
}

// ExpireLeases runs a bounded server-side expiration batch.
func (s *PostgresStore) ExpireLeases(ctx context.Context, limit int) (result int, err error) {
	limit, err = requireBoundedLimit(limit, 100, maxMaintenanceBatchSize, "lease expiry limit")
	if err != nil {
		return 0, err
	}
	return rpcScalar(ctx, s, "expire_leases", scalarInt, limit)
}

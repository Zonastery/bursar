package bursar

import (
	"context"
	"encoding/json"
	"strings"
)

func balanceFromState(userID string, state map[string]any, operation string) (BalanceResult, error) {
	if state == nil {
		return BalanceResult{UserID: userID, Balance: DecimalZero, LifetimePurchased: DecimalZero}, nil
	}
	balance, err := rowAmount(state, "balance", operation)
	if err != nil {
		return BalanceResult{}, err
	}
	lifetime, err := rowAmount(state, "lifetime_purchased", operation)
	if err != nil {
		return BalanceResult{}, err
	}
	return BalanceResult{UserID: userID, Balance: balance, LifetimePurchased: lifetime}, nil
}

func availableFromState(userID string, state map[string]any, operation string) (AvailableResult, error) {
	if state == nil {
		return AvailableResult{UserID: userID, Balance: DecimalZero, Reserved: DecimalZero, Available: DecimalZero}, nil
	}
	balance, err := rowAmount(state, "balance", operation)
	if err != nil {
		return AvailableResult{}, err
	}
	reserved, err := rowAmount(state, "reserved", operation)
	if err != nil {
		return AvailableResult{}, err
	}
	available, err := rowAmount(state, "available", operation)
	if err != nil {
		return AvailableResult{}, err
	}
	return AvailableResult{UserID: userID, Balance: balance, Reserved: reserved, Available: available}, nil
}

// GetBalance returns a tenant-scoped committed credit balance.
func (s *PostgresStore) GetBalance(ctx context.Context, userID string) (result BalanceResult, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	return rpcOptionalRow(ctx, s, "get_credit_state", func(row map[string]any) (BalanceResult, error) {
		return balanceFromState(userID, row, "get_credit_state")
	}, userID)
}

// GetAvailable returns a tenant-scoped advisory balance net of active leases.
func (s *PostgresStore) GetAvailable(ctx context.Context, userID string) (result AvailableResult, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	return rpcOptionalRow(ctx, s, "get_credit_state", func(row map[string]any) (AvailableResult, error) {
		return availableFromState(userID, row, "get_credit_state")
	}, userID)
}

// AddCredits posts an idempotent grant or adjustment through the authoritative
// post_credit RPC. A replay returns the original committed result.
func (s *PostgresStore) AddCredits(ctx context.Context, userID string, amount Amount, options AddCreditsOptions) (result AddCreditsResult, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	idempotencyKey, err := requireStableKey(options.IdempotencyKey, "add credits idempotency key")
	if err != nil {
		return result, err
	}
	entryType := strings.TrimSpace(options.Type)
	if entryType == "" {
		entryType = "adjustment"
	}
	metadataJSON, err := marshalCreditMetadata(options.Metadata)
	if err != nil {
		return result, err
	}
	entryKind := "grant"
	if amount.IsNegative() {
		entryKind = "adjustment"
	} else if entryType == "purchase" {
		entryKind = "purchase"
	}
	return rpcRow(ctx, s, "post_credit", func(row map[string]any) (AddCreditsResult, error) {
		return addCreditsResultFromRow(userID, amount, row)
	},
		userID, entryKind, amountArgument(amount), entryType, idempotencyKey, metadataJSON,
		nullableText(options.Bucket), nil, nullableTime(options.ExpiresAt), "0",
	)
}

func addCreditsResultFromRow(userID string, amount Amount, row map[string]any) (AddCreditsResult, error) {
	if errorCode := optionalRowText(row, "error_code"); errorCode != "" {
		if errorCode == "idempotency_conflict" || errorCode == "insufficient_credits" {
			return AddCreditsResult{}, creditBusinessError("post_credit", userID, errorCode)
		}
		return AddCreditsResult{}, NewStoreError("post_credit failed: "+errorCode, ErrorOptions{Details: map[string]any{"error_code": errorCode}})
	}
	entryID, err := requiredRowText(row, "entry_id", "post_credit")
	if err != nil {
		return AddCreditsResult{}, err
	}
	newBalance, err := rowAmount(row, "balance_after", "post_credit")
	if err != nil {
		return AddCreditsResult{}, err
	}
	lifetime, err := rowAmount(row, "lifetime_purchased", "post_credit")
	if err != nil {
		return AddCreditsResult{}, err
	}
	idempotent, err := rowBool(row, "replayed", "post_credit")
	if err != nil {
		return AddCreditsResult{}, err
	}
	bucket := optionalRowText(row, "resolved_bucket_key")
	if amount.GreaterThan(DecimalZero) && bucket == "" {
		return AddCreditsResult{}, NewStoreError("post_credit returned no destination bucket", ErrorOptions{})
	}
	return AddCreditsResult{EntryID: entryID, UserID: userID, Amount: QuantizeMoney(amount), NewBalance: newBalance, LifetimePurchased: lifetime, Bucket: bucket, Idempotent: idempotent}, nil
}

// DeductWithAllowance atomically consumes allowance and debits the remainder.
func (s *PostgresStore) DeductWithAllowance(ctx context.Context, userID string, amount Amount, options DeductWithAllowanceOptions) (DeductionResult, error) {
	operation := strings.TrimSpace(options.Operation)
	if operation == "" {
		operation = "usage"
	}
	return postUsage(ctx, s, userID, operation, amount, RecordUsageOptions{
		OperationUsageOptions: options.OperationUsageOptions,
		IdempotencyKey:        options.IdempotencyKey,
		Metadata:              options.Metadata,
	}, BillingDispositionBillable, deductionResultFromRow)
}

// RecordUsage writes a priced usage receipt without a second account debit.
func (s *PostgresStore) RecordUsage(ctx context.Context, userID, operation string, requested Amount, options RecordUsageOptions) (UsageRecordResult, error) {
	return postUsage(ctx, s, userID, operation, requested, options, BillingDispositionRecordOnly, usageRecordFromRow)
}

// Validate the disposition-specific receipt before committing the posting.
func postUsage[T any](ctx context.Context, store *PostgresStore, userID, operation string, amount Amount, options RecordUsageOptions, disposition BillingDisposition, parse func(string, map[string]any) (T, error)) (result T, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	operation, err = requireText(operation, "operation")
	if err != nil {
		return result, err
	}
	action := "deduct"
	if disposition == BillingDispositionRecordOnly {
		action = "record usage"
	}
	if _, err = requireNonNegativeAmount(amount, action); err != nil {
		return result, err
	}
	key, err := requireStableKey(options.IdempotencyKey, action+" idempotency key")
	if err != nil {
		return result, err
	}
	metadata, measures, dimensions, err := operationPayload(options.OperationUsageOptions, options.Metadata)
	if err != nil {
		return result, err
	}
	return rpcRow(ctx, store, "post_usage", func(row map[string]any) (T, error) {
		return parse(userID, row)
	},
		userID, operation, amountArgument(amount), key, string(disposition),
		nullableText(options.Feature), nullableText(options.Model), nullableText(options.Region),
		metadata, measures, dimensions, expectedPlanID(options.ExpectedPricing),
		expectedCatalogVersion(options.ExpectedPricing),
	)
}

func deductionResultFromRow(userID string, row map[string]any) (DeductionResult, error) {
	charged, err := rowAmount(row, "charged", "post_usage")
	if err != nil {
		return DeductionResult{}, err
	}
	allowance, err := rowAmount(row, "allowance_covered", "post_usage")
	if err != nil {
		return DeductionResult{}, err
	}
	if errorCode := optionalRowText(row, "error_code"); errorCode != "" {
		return DeductionResult{UserID: userID, Amount: charged, AllowanceConsumed: allowance, ErrorCode: errorCode}, nil
	}
	requested, err := rowAmount(row, "requested", "post_usage")
	if err != nil || !charged.Add(allowance).Equal(requested) {
		return DeductionResult{}, NewStoreError("post_usage returned an inconsistent charge total", ErrorOptions{Cause: err})
	}
	return postedDeductionFromRow(userID, "post_usage", row, charged, allowance)
}

// Direct charges already return the net debit. Lease settlements return the
// gross amount, so the settlement parser subtracts the allowance exactly once.
func postedDeductionFromRow(userID, operation string, row map[string]any, charged, allowance Amount) (DeductionResult, error) {
	if charged.IsNegative() || allowance.IsNegative() {
		return DeductionResult{}, NewStoreError(operation+" returned a negative debit or allowance", ErrorOptions{})
	}
	entryID := optionalRowText(row, "ledger_entry_id")
	if (entryID == "") != charged.IsZero() {
		return DeductionResult{}, NewStoreError(operation+" ledger entry does not match charged amount", ErrorOptions{})
	}
	chargeID, err := requiredRowText(row, "charge_id", operation)
	if err != nil {
		return DeductionResult{}, err
	}
	idempotent, err := rowBool(row, "replayed", operation)
	if err != nil {
		return DeductionResult{}, err
	}
	balanceAfter, err := rowAmount(row, "balance_after", operation)
	if err != nil {
		return DeductionResult{}, err
	}
	breakdown, err := amountMap(row["bucket_breakdown"], operation+".bucket_breakdown")
	if err != nil {
		return DeductionResult{}, err
	}
	if breakdown == nil {
		return DeductionResult{}, NewStoreError(operation+" returned no bucket_breakdown", ErrorOptions{})
	}
	return DeductionResult{
		EntryID: entryID, UsageChargeID: chargeID, UserID: userID, Amount: charged,
		BalanceAfter: creditAmountPointer(balanceAfter), AllowanceConsumed: allowance,
		Idempotent: idempotent, BucketBreakdown: breakdown,
	}, nil
}

func usageRecordFromRow(userID string, row map[string]any) (UsageRecordResult, error) {
	requested, err := rowAmount(row, "requested", "post_usage")
	if err != nil {
		return UsageRecordResult{}, err
	}
	for _, field := range []string{"charged", "allowance_covered"} {
		value, err := rowAmount(row, field, "post_usage")
		if err != nil || !value.IsZero() {
			return UsageRecordResult{}, NewStoreError("post_usage returned a debit for record-only usage", ErrorOptions{Cause: err})
		}
	}
	// SQL NULL JSONB values arrive as typed nil byte slices.
	breakdown := row["bucket_breakdown"]
	if raw, ok := breakdown.([]byte); ok && raw == nil {
		breakdown = nil
	}
	if row["ledger_entry_id"] != nil || row["balance_after"] != nil || breakdown != nil {
		return UsageRecordResult{}, NewStoreError("post_usage returned ledger details for record-only usage", ErrorOptions{})
	}
	idempotent, err := rowBool(row, "replayed", "post_usage")
	if err != nil {
		return UsageRecordResult{}, err
	}
	if errorCode := optionalRowText(row, "error_code"); errorCode != "" {
		if row["charge_id"] != nil || idempotent {
			return UsageRecordResult{}, NewStoreError("post_usage returned a receipt on denial", ErrorOptions{})
		}
		return UsageRecordResult{UserID: userID, Requested: requested, ErrorCode: errorCode}, nil
	}
	usageID, err := requiredRowText(row, "charge_id", "post_usage")
	if err != nil {
		return UsageRecordResult{}, err
	}
	return UsageRecordResult{UsageID: usageID, UserID: userID, Requested: requested, Idempotent: idempotent}, nil
}

// GetBucketBalances retrieves the server-calculated bucket breakdown ordered
// by priority. The RPC supplies the synthetic default bucket when applicable.
func (s *PostgresStore) GetBucketBalances(ctx context.Context, userID string) (result BucketBalancesResult, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	return rpcRows(ctx, s, "get_credit_bucket_balances", func(rows []map[string]any) (BucketBalancesResult, error) {
		return bucketBalancesFromRows(userID, rows)
	}, userID)
}

func bucketBalancesFromRows(userID string, rows []map[string]any) (BucketBalancesResult, error) {
	buckets := make([]BucketBalance, 0, len(rows))
	total := DecimalZero
	for _, row := range rows {
		bucketKey, err := requiredRowText(row, "bucket_key", "get_credit_bucket_balances")
		if err != nil {
			return BucketBalancesResult{}, err
		}
		label, err := requiredRowText(row, "label", "get_credit_bucket_balances")
		if err != nil {
			return BucketBalancesResult{}, err
		}
		priority, err := rowInt(row, "priority", "get_credit_bucket_balances")
		if err != nil {
			return BucketBalancesResult{}, err
		}
		expires, err := rowBool(row, "expires", "get_credit_bucket_balances")
		if err != nil {
			return BucketBalancesResult{}, err
		}
		balance, err := rowAmount(row, "balance", "get_credit_bucket_balances")
		if err != nil {
			return BucketBalancesResult{}, err
		}
		buckets = append(buckets, BucketBalance{BucketKey: bucketKey, Label: label, Priority: priority, Expires: expires, Balance: balance})
		total = total.Add(balance)
	}
	return BucketBalancesResult{UserID: userID, Buckets: buckets, TotalBalance: total}, nil
}

// ExecuteGrantProgram executes an idempotent configured award event and
// returns every recipient outcome produced by the server-side program.
func (s *PostgresStore) ExecuteGrantProgram(ctx context.Context, request ExecuteGrantProgramRequest) (result []GrantProgramAwardResult, err error) {
	request.Trigger, err = requireText(request.Trigger, "grant trigger")
	if err != nil {
		return nil, err
	}
	request.ProgramKey, err = requireText(request.ProgramKey, "grant program key")
	if err != nil {
		return nil, err
	}
	request.SubjectID, err = requireText(request.SubjectID, "grant subject ID")
	if err != nil {
		return nil, err
	}
	request.EventKey, err = requireStableKey(request.EventKey, "grant event key")
	if err != nil {
		return nil, err
	}
	metadata, err := marshalCreditMetadata(request.Metadata)
	if err != nil {
		return nil, err
	}
	return rpcRows(ctx, s, "execute_grant_program", grantProgramAwardsFromRows,
		request.Trigger, request.ProgramKey, request.SubjectID, request.EventKey,
		nullableText(request.ReferrerSubjectID), nullableText(request.Region), metadata,
	)
}

// ProvisionSubjectAccount applies the active signup policy in one transaction.
func (s *PostgresStore) ProvisionSubjectAccount(ctx context.Context, input AccountCreatedInput) (result AccountCreatedResult, err error) {
	metadata, err := marshalCreditMetadata(input.Metadata)
	if err != nil {
		return result, err
	}
	return rpcRow(ctx, s, "provision_subject_account", func(row map[string]any) (AccountCreatedResult, error) {
		return accountCreatedFromRow(input.AccountID, row)
	}, input.AccountID, input.EventKey, nullableText(input.Region), metadata)
}

func accountCreatedFromRow(accountID string, row map[string]any) (AccountCreatedResult, error) {
	switch code := optionalRowText(row, "error_code"); code {
	case "missing_active_catalog":
		return AccountCreatedResult{}, NewError("no active Bursar catalog is available", ErrorOptions{Code: ErrorCodeCatalogNotLoaded, Category: ErrorCategoryNotFound})
	case "missing_default_plan":
		return AccountCreatedResult{}, NewError("active catalog has no default account plan", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest})
	case "":
	default:
		return AccountCreatedResult{}, NewStoreError("account provisioning failed: "+code, ErrorOptions{})
	}
	plan, err := requiredRowText(row, "plan_key", "provision_subject_account")
	if err != nil {
		return AccountCreatedResult{}, err
	}
	assigned, err := rowBool(row, "plan_assigned", "provision_subject_account")
	if err != nil {
		return AccountCreatedResult{}, err
	}
	var raw []byte
	switch value := rowValue(row, "grants").(type) {
	case []byte:
		raw = value
	case string:
		raw = []byte(value)
	default:
		raw, err = json.Marshal(value)
	}
	if err != nil {
		return AccountCreatedResult{}, err
	}
	var grantRows []map[string]any
	if err = json.Unmarshal(raw, &grantRows); err != nil || grantRows == nil {
		return AccountCreatedResult{}, NewStoreError("account provisioning returned malformed grants", ErrorOptions{Cause: err})
	}
	grants, err := grantProgramAwardsFromRows(grantRows)
	if err != nil {
		return AccountCreatedResult{}, err
	}
	return AccountCreatedResult{AccountID: accountID, PlanKey: plan, PlanAssigned: assigned, Grants: grants}, nil
}

func grantProgramAwardsFromRows(rows []map[string]any) ([]GrantProgramAwardResult, error) {
	result := make([]GrantProgramAwardResult, 0, len(rows))
	for _, row := range rows {
		errorCode := optionalRowText(row, "error_code")
		amount := DecimalZero
		var err error
		if rowValue(row, "amount") != nil {
			amount, err = rowAmount(row, "amount", "execute_grant_program")
			if err != nil {
				return nil, err
			}
		} else if errorCode == "" {
			return nil, NewStoreError("execute_grant_program returned no amount", ErrorOptions{})
		}
		idempotent, err := rowBool(row, "replayed", "execute_grant_program")
		if err != nil {
			return nil, err
		}
		result = append(result, GrantProgramAwardResult{
			GrantEventID:       optionalRowText(row, "grant_event_id"),
			GrantAwardID:       optionalRowText(row, "grant_award_id"),
			RecipientSubjectID: optionalRowText(row, "recipient_subject_id"),
			LedgerEntryID:      optionalRowText(row, "ledger_entry_id"),
			Amount:             amount,
			Idempotent:         idempotent,
			ErrorCode:          errorCode,
		})
	}
	return result, nil
}

// SweepExpiredCredits asks PostgreSQL to identify or expire a bounded batch of
// credit lots. It never reconstructs balances in process memory.
func (s *PostgresStore) SweepExpiredCredits(ctx context.Context, dryRun bool, userID string, limit int) (result SweepResult, err error) {
	limit, err = requireBoundedLimit(limit, 100, maxMaintenanceBatchSize, "credit expiry limit")
	if err != nil {
		return result, err
	}
	if userID != "" {
		userID, err = requireText(userID, "user ID")
		if err != nil {
			return result, err
		}
	}
	return rpcRow(ctx, s, "sweep_expired_lots", func(row map[string]any) (SweepResult, error) {
		return sweepResultFromRow(row, dryRun)
	}, limit, nullableText(userID), dryRun)
}

func sweepResultFromRow(row map[string]any, dryRun bool) (SweepResult, error) {
	count, err := rowInt(row, "expired_count", "sweep_expired_lots")
	if err != nil {
		return SweepResult{}, err
	}
	amount, err := rowAmount(row, "expired_amount", "sweep_expired_lots")
	if err != nil {
		return SweepResult{}, err
	}
	byBucket, err := amountMap(rowValue(row, "expired_by_bucket"), "sweep_expired_lots.expired_by_bucket")
	if err != nil {
		return SweepResult{}, err
	}
	return SweepResult{ExpiredCount: count, ExpiredAmount: amount, DryRun: dryRun, ExpiredByBucket: byBucket}, nil
}

// RevokeCreditsByEntryType removes remaining lots attributable to an operation
// type through the database's LIFO revocation policy.
func (s *PostgresStore) RevokeCreditsByEntryType(ctx context.Context, userID, entryType string) (result RevokeCreditsResult, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	entryType, err = requireText(entryType, "entry type")
	if err != nil {
		return result, err
	}
	return rpcRow(ctx, s, "revoke_subject_credits_by_operation", func(row map[string]any) (RevokeCreditsResult, error) {
		return revokeCreditsResultFromRow(userID, entryType, row)
	}, userID, entryType)
}

func revokeCreditsResultFromRow(userID, entryType string, row map[string]any) (RevokeCreditsResult, error) {
	if errorCode := optionalRowText(row, "error_code"); errorCode != "" {
		return RevokeCreditsResult{}, NewStoreError("revoke_subject_credits_by_operation failed: "+errorCode, ErrorOptions{Details: map[string]any{"error_code": errorCode}})
	}
	revoked, err := rowAmount(row, "revoked", "revoke_subject_credits_by_operation")
	if err != nil {
		return RevokeCreditsResult{}, err
	}
	balanceAfter, err := rowAmount(row, "balance_after", "revoke_subject_credits_by_operation")
	if err != nil {
		return RevokeCreditsResult{}, err
	}
	return RevokeCreditsResult{UserID: userID, EntryType: entryType, Revoked: revoked, BalanceAfter: balanceAfter}, nil
}

// ReverseUsageCharge reverses a subject-owned charge through the database.
func (s *PostgresStore) ReverseUsageCharge(ctx context.Context, userID, chargeID string, options ReverseUsageChargeOptions) (UsageChargeReversal, error) {
	userID, err := requireText(userID, "user ID")
	if err != nil {
		return UsageChargeReversal{}, err
	}
	chargeID, err = requireText(chargeID, "usage charge ID")
	if err != nil {
		return UsageChargeReversal{}, err
	}
	key, err := requireStableKey(options.IdempotencyKey, "idempotency key")
	if err != nil {
		return UsageChargeReversal{}, err
	}
	data, err := marshalCreditMetadata(options.Metadata)
	if err != nil {
		return UsageChargeReversal{}, err
	}
	return rpcRow(ctx, s, "reverse_usage_charge", func(row map[string]any) (UsageChargeReversal, error) {
		refunded, err := optionalRowAmount(row, "refunded_amount", "reverse_usage_charge")
		if err != nil {
			return UsageChargeReversal{}, err
		}
		allowance, err := optionalRowAmount(row, "allowance_restored", "reverse_usage_charge")
		if err != nil {
			return UsageChargeReversal{}, err
		}
		replayed, err := rowBool(row, "replayed", "reverse_usage_charge")
		if err != nil {
			return UsageChargeReversal{}, err
		}
		return UsageChargeReversal{ReversalID: optionalRowText(row, "reversal_id"), RefundEntryID: optionalRowText(row, "refund_entry_id"), RefundedAmount: refunded, AllowanceRestored: allowance, Replayed: replayed, ErrorCode: optionalRowText(row, "error_code")}, nil
	}, userID, chargeID, key, nullableText(options.Reason), data)
}

// RefundCredits posts an idempotent entry-scoped refund through the database.
func (s *PostgresStore) RefundCredits(ctx context.Context, entryID string, amount *Amount, reason string, metadata CreditMetadata, idempotencyKey string) (result RefundResult, err error) {
	entryID, err = requireText(entryID, "ledger entry ID")
	if err != nil {
		return result, err
	}
	idempotencyKey, err = requireStableKey(idempotencyKey, "refund idempotency key")
	if err != nil {
		return result, err
	}
	if amount != nil {
		if _, err = requirePositiveAmount(*amount, "refund"); err != nil {
			return result, err
		}
	}
	metadataJSON, err := marshalCreditMetadata(metadata)
	if err != nil {
		return result, err
	}
	var amountValue any
	if amount != nil {
		amountValue = amountArgument(*amount)
	}
	return rpcRow(ctx, s, "refund_credit_by_entry", func(row map[string]any) (RefundResult, error) {
		return refundResultFromRow(entryID, row)
	}, entryID, amountValue, idempotencyKey, nullableText(reason), metadataJSON)
}

func refundResultFromRow(originalEntryID string, row map[string]any) (RefundResult, error) {
	refunded, err := optionalRowAmount(row, "amount", "refund_credit_by_entry")
	if err != nil {
		return RefundResult{}, err
	}
	balanceAfter, err := optionalRowAmount(row, "balance_after", "refund_credit_by_entry")
	if err != nil {
		return RefundResult{}, err
	}
	errorCode := optionalRowText(row, "error_code")
	entryID := optionalRowText(row, "entry_id")
	if errorCode != "" {
		entryID = ""
	}
	return RefundResult{RefundEntryID: entryID, OriginalEntryID: originalEntryID, UserID: optionalRowText(row, "subject_id"), Amount: refunded, NewBalance: balanceAfter, ErrorCode: errorCode}, nil
}

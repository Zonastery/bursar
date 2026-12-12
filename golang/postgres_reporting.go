package bursar

import (
	"context"
	"time"
)

func requireTimeRange(start, end time.Time, operation string) error {
	if start.IsZero() || end.IsZero() {
		return errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "%s requires start and end timestamps", operation)
	}
	if end.Before(start) {
		return errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "%s end timestamp must not precede start", operation)
	}
	return nil
}

// SpendByUser aggregates spend for a tenant-scoped time range.
func (s *PostgresStore) SpendByUser(ctx context.Context, start, end time.Time) (result []SpendByUserRow, err error) {
	if err = requireTimeRange(start, end, "spend by user"); err != nil {
		return nil, err
	}
	return rpcRows(ctx, s, "spend_by_user", spendByUserFromRows, start.UTC(), end.UTC())
}

func spendByUserFromRows(rows []map[string]any) ([]SpendByUserRow, error) {
	result := make([]SpendByUserRow, 0, len(rows))
	for _, row := range rows {
		amount, err := rowAmount(row, "total_spend", "spend_by_user")
		if err != nil {
			return nil, err
		}
		count, err := rowInt(row, "charge_count", "spend_by_user")
		if err != nil {
			return nil, err
		}
		identity, err := requiredRowText(row, "subject_id", "spend_by_user")
		if err != nil {
			return nil, err
		}
		result = append(result, SpendByUserRow{UserID: identity, TotalSpend: amount, EntryCount: count})
	}
	return result, nil
}

// SpendByModel aggregates spend for a tenant-scoped time range.
func (s *PostgresStore) SpendByModel(ctx context.Context, start, end time.Time) (result []SpendByModelRow, err error) {
	if err = requireTimeRange(start, end, "spend by model"); err != nil {
		return nil, err
	}
	return rpcRows(ctx, s, "spend_by_model", spendByModelFromRows, start.UTC(), end.UTC())
}

func spendByModelFromRows(rows []map[string]any) ([]SpendByModelRow, error) {
	result := make([]SpendByModelRow, 0, len(rows))
	for _, row := range rows {
		amount, err := rowAmount(row, "total_spend", "spend_by_model")
		if err != nil {
			return nil, err
		}
		count, err := rowInt(row, "charge_count", "spend_by_model")
		if err != nil {
			return nil, err
		}
		identity, err := requiredRowText(row, "model", "spend_by_model")
		if err != nil {
			return nil, err
		}
		result = append(result, SpendByModelRow{Model: identity, TotalSpend: amount, EntryCount: count})
	}
	return result, nil
}

// TopUsers returns the highest-spend subjects, preserving the canonical
// spend_by_user RPC ordering and tenant scope.
func (s *PostgresStore) TopUsers(ctx context.Context, limit int, start, end time.Time) (result []TopUserRow, err error) {
	if err = requireTimeRange(start, end, "top users"); err != nil {
		return nil, err
	}
	limit, err = requireBoundedLimit(limit, defaultPageSize, maxPageSize, "top user limit")
	if err != nil {
		return nil, err
	}
	return rpcRows(ctx, s, "spend_by_user", topUsersFromRows, start.UTC(), end.UTC(), limit)
}

func topUsersFromRows(rows []map[string]any) ([]TopUserRow, error) {
	result := make([]TopUserRow, 0, len(rows))
	for _, row := range rows {
		amount, err := rowAmount(row, "total_spend", "spend_by_user")
		if err != nil {
			return nil, err
		}
		identity, err := requiredRowText(row, "subject_id", "spend_by_user")
		if err != nil {
			return nil, err
		}
		result = append(result, TopUserRow{UserID: identity, TotalSpend: amount})
	}
	return result, nil
}

func rowCalendarDate(row map[string]any, key, operation string) (time.Time, error) {
	value := rowValue(row, key)
	if timestamp, ok := value.(time.Time); ok {
		return time.Date(timestamp.Year(), timestamp.Month(), timestamp.Day(), 0, 0, 0, 0, time.UTC), nil
	}
	text, ok := textValue(value)
	if !ok {
		return time.Time{}, NewStoreError(operation+" returned an invalid "+key, ErrorOptions{})
	}
	parsed, err := time.Parse("2006-01-02", text)
	if err != nil {
		return time.Time{}, NewStoreError(operation+" returned an invalid "+key, ErrorOptions{Cause: err})
	}
	return parsed.UTC(), nil
}

// DailySpend returns daily tenant-spend aggregates.
func (s *PostgresStore) DailySpend(ctx context.Context, start, end time.Time) (result []DailySpendRow, err error) {
	if err = requireTimeRange(start, end, "daily spend"); err != nil {
		return nil, err
	}
	return rpcRows(ctx, s, "daily_spend", dailySpendFromRows, start.UTC(), end.UTC())
}

func dailySpendFromRows(rows []map[string]any) ([]DailySpendRow, error) {
	result := make([]DailySpendRow, 0, len(rows))
	for _, row := range rows {
		date, err := rowCalendarDate(row, "day", "daily_spend")
		if err != nil {
			return nil, err
		}
		amount, err := rowAmount(row, "total_spend", "daily_spend")
		if err != nil {
			return nil, err
		}
		count, err := rowInt(row, "charge_count", "daily_spend")
		if err != nil {
			return nil, err
		}
		result = append(result, DailySpendRow{Date: date, TotalSpend: amount, EntryCount: count})
	}
	return result, nil
}

// AggregateStats returns the standard tenant-spend rollup.
func (s *PostgresStore) AggregateStats(ctx context.Context, start, end time.Time) (result AggregateStats, err error) {
	if err = requireTimeRange(start, end, "aggregate usage stats"); err != nil {
		return result, err
	}
	return rpcRow(ctx, s, "aggregate_usage_stats", aggregateStatsFromRow, start.UTC(), end.UTC())
}

func aggregateStatsFromRow(row map[string]any) (AggregateStats, error) {
	consumed, err := rowAmount(row, "total_credits_consumed", "aggregate_usage_stats")
	if err != nil {
		return AggregateStats{}, err
	}
	activeUsers, err := rowInt(row, "active_users", "aggregate_usage_stats")
	if err != nil {
		return AggregateStats{}, err
	}
	average, err := rowAmount(row, "avg_daily_spend", "aggregate_usage_stats")
	if err != nil {
		return AggregateStats{}, err
	}
	return AggregateStats{TotalCreditsConsumed: consumed, ActiveUsers: activeUsers, AverageDailySpend: average, TopModel: optionalRowText(row, "top_model"), TopUser: optionalRowText(row, "top_user")}, nil
}

func ledgerEntryFromRow(row map[string]any, operation string) (LedgerEntry, error) {
	entryID, err := requiredRowText(row, "entry_id", operation)
	if err != nil {
		return LedgerEntry{}, err
	}
	accountID, err := requiredRowText(row, "account_id", operation)
	if err != nil {
		return LedgerEntry{}, err
	}
	amount, err := rowAmount(row, "amount", operation)
	if err != nil {
		return LedgerEntry{}, err
	}
	createdAt, err := rowTime(row, "created_at", operation)
	if err != nil {
		return LedgerEntry{}, err
	}
	metadata, err := jsonMap(rowValue(row, "metadata"), operation+".metadata")
	if err != nil {
		return LedgerEntry{}, err
	}
	return LedgerEntry{
		EntryID:          entryID,
		AccountID:        accountID,
		ActorUserID:      optionalRowText(row, "actor_user_id"),
		Amount:           amount,
		EntryType:        optionalRowText(row, "entry_type"),
		Operation:        optionalRowText(row, "operation"),
		ReferenceEntryID: optionalRowText(row, "reference_entry_id"),
		IdempotencyKey:   optionalRowText(row, "idempotency_key"),
		Metadata:         CreditMetadata(metadata),
		CreatedAt:        createdAt,
	}, nil
}

func validateLedgerOptions(options ListLedgerEntriesOptions) (int, error) {
	limit, err := requireBoundedLimit(options.Limit, defaultPageSize, maxLedgerPageSize, "ledger page limit")
	if err != nil {
		return 0, err
	}
	if options.To != nil && options.From != nil && options.To.Before(*options.From) {
		return 0, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "ledger end timestamp must not precede start")
	}
	return limit, nil
}

func (s *PostgresStore) listLedger(ctx context.Context, userID string, options ListLedgerEntriesOptions, usageOnly bool) (result LedgerPage, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	limit, err := validateLedgerOptions(options)
	if err != nil {
		return result, err
	}
	entryTypes := options.EntryTypes
	if usageOnly {
		entryTypes = []string{"usage"}
	}
	cursorAt := any(nil)
	cursorID := any(nil)
	if options.Cursor != nil {
		if options.Cursor.CreatedAt.IsZero() {
			return result, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "ledger cursor timestamp is required")
		}
		var cursorErr error
		cursorID, cursorErr = requireText(options.Cursor.EntryID, "ledger cursor entry ID")
		if cursorErr != nil {
			return result, cursorErr
		}
		cursorAt = options.Cursor.CreatedAt.UTC()
	}
	err = s.withTx(ctx, func(ctx context.Context, tx *PostgresTransaction) error {
		rows, err := tx.Call(ctx, "list_ledger", userID, cursorAt, cursorID, limit+1, entryTypes, nullableTime(options.From), nullableTime(options.To), usageOnly)
		if err != nil {
			return err
		}
		hasMore := len(rows) > limit
		if hasMore {
			rows = rows[:limit]
		}
		items := make([]LedgerEntry, 0, len(rows))
		for _, row := range rows {
			item, err := ledgerEntryFromRow(row, "list_ledger")
			if err != nil {
				return err
			}
			items = append(items, item)
		}
		result = LedgerPage{Items: items}
		if hasMore && len(items) > 0 {
			last := items[len(items)-1]
			result.NextCursor = &LedgerCursor{CreatedAt: last.CreatedAt, EntryID: last.EntryID}
		}
		return nil
	})
	return result, err
}

// ListLedgerEntries lists subject-visible ledger entries with a stable cursor.
func (s *PostgresStore) ListLedgerEntries(ctx context.Context, userID string, options ListLedgerEntriesOptions) (LedgerPage, error) {
	return s.listLedger(ctx, userID, options, false)
}

// ListUsageEntries lists usage-only ledger entries with the canonical ledger cursor.
func (s *PostgresStore) ListUsageEntries(ctx context.Context, userID string, options ListLedgerEntriesOptions) (LedgerPage, error) {
	return s.listLedger(ctx, userID, options, true)
}

func usageChargeFromRow(row map[string]any, operation string) (UsageCharge, error) {
	usageID, err := requiredRowText(row, "usage_id", operation)
	if err != nil {
		return UsageCharge{}, err
	}
	accountID, err := requiredRowText(row, "account_id", operation)
	if err != nil {
		return UsageCharge{}, err
	}
	requested, err := rowAmount(row, "requested", operation)
	if err != nil {
		return UsageCharge{}, err
	}
	charged, err := rowAmount(row, "charged", operation)
	if err != nil {
		return UsageCharge{}, err
	}
	allowanceRequested, err := rowAmount(row, "allowance_requested", operation)
	if err != nil {
		return UsageCharge{}, err
	}
	allowanceCovered, err := rowAmount(row, "allowance_covered", operation)
	if err != nil {
		return UsageCharge{}, err
	}
	eventAt, err := rowTime(row, "event_at", operation)
	if err != nil {
		return UsageCharge{}, err
	}
	createdAt, err := rowTime(row, "created_at", operation)
	if err != nil {
		return UsageCharge{}, err
	}
	metadata, err := jsonMap(rowValue(row, "metadata"), operation+".metadata")
	if err != nil {
		return UsageCharge{}, err
	}
	return UsageCharge{
		UsageID:            usageID,
		AccountID:          accountID,
		Operation:          optionalRowText(row, "operation"),
		Requested:          requested,
		Charged:            charged,
		AllowanceRequested: allowanceRequested,
		AllowanceCovered:   allowanceCovered,
		BillingDisposition: optionalRowText(row, "billing_disposition"),
		Feature:            optionalRowText(row, "feature"),
		Model:              optionalRowText(row, "model"),
		Region:             optionalRowText(row, "region"),
		EventAt:            eventAt,
		IdempotencyKey:     optionalRowText(row, "idempotency_key"),
		Metadata:           CreditMetadata(metadata),
		CreatedAt:          createdAt,
	}, nil
}

// ListUsageCharges lists metered usage receipts, including allowance-covered
// and (optionally) record-only events.
func (s *PostgresStore) ListUsageCharges(ctx context.Context, userID string, options ListUsageChargesOptions) (result UsageChargePage, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	limit, err := requireBoundedLimit(options.Limit, defaultPageSize, maxLedgerPageSize, "usage charge page limit")
	if err != nil {
		return result, err
	}
	if options.To != nil && options.From != nil && options.To.Before(*options.From) {
		return result, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "usage charge end timestamp must not precede start")
	}
	cursorAt := any(nil)
	cursorID := any(nil)
	if options.Cursor != nil {
		if options.Cursor.EventAt.IsZero() {
			return result, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "usage charge cursor timestamp is required")
		}
		cursorID, err = requireText(options.Cursor.UsageID, "usage charge cursor ID")
		if err != nil {
			return result, err
		}
		cursorAt = options.Cursor.EventAt.UTC()
	}
	includeRecordOnly := true
	if options.IncludeRecordOnly != nil {
		includeRecordOnly = *options.IncludeRecordOnly
	}
	err = s.withTx(ctx, func(ctx context.Context, tx *PostgresTransaction) error {
		rows, err := tx.Call(ctx, "list_usage_charges", userID, cursorAt, cursorID, limit+1, nullableTime(options.From), nullableTime(options.To), includeRecordOnly)
		if err != nil {
			return err
		}
		hasMore := len(rows) > limit
		if hasMore {
			rows = rows[:limit]
		}
		items := make([]UsageCharge, 0, len(rows))
		for _, row := range rows {
			item, err := usageChargeFromRow(row, "list_usage_charges")
			if err != nil {
				return err
			}
			items = append(items, item)
		}
		result = UsageChargePage{Items: items}
		if hasMore && len(items) > 0 {
			last := items[len(items)-1]
			result.NextCursor = &UsageChargeCursor{EventAt: last.EventAt, UsageID: last.UsageID}
		}
		return nil
	})
	return result, err
}

// GetOperationReceipt reads the subject-owned durable charge or lease receipt.
func (s *PostgresStore) GetOperationReceipt(ctx context.Context, userID, key string, kind OperationReceiptKind) (result *OperationReceipt, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return nil, err
	}
	key, err = requireStableKey(key, "idempotency key")
	if err != nil {
		return nil, err
	}
	if kind != OperationReceiptCharge && kind != OperationReceiptLease {
		return nil, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "receipt kind must be charge or lease")
	}
	return rpcRows(ctx, s, "get_operation_receipt", func(rows []map[string]any) (*OperationReceipt, error) {
		if len(rows) == 0 {
			return nil, nil
		}
		if len(rows) != 1 {
			return nil, NewStoreError("get_operation_receipt returned multiple rows", ErrorOptions{})
		}
		receipt, err := operationReceiptFromRow(rows[0], kind)
		if err != nil {
			return nil, err
		}
		return &receipt, nil
	}, userID, key, string(kind))
}

func operationReceiptFromRow(row map[string]any, kind OperationReceiptKind) (OperationReceipt, error) {
	const operation = "get_operation_receipt"
	actualKind, err := requiredRowText(row, "kind", operation)
	if err != nil {
		return OperationReceipt{}, err
	}
	if actualKind != string(kind) {
		return OperationReceipt{}, NewStoreError(operation+" returned an invalid kind", ErrorOptions{})
	}
	id, err := requiredRowText(row, "receipt_id", operation)
	if err != nil {
		return OperationReceipt{}, err
	}
	name, err := requiredRowText(row, "operation", operation)
	if err != nil {
		return OperationReceipt{}, err
	}
	requested, err := rowAmount(row, "requested", operation)
	if err != nil {
		return OperationReceipt{}, err
	}
	charged, err := optionalRowAmount(row, "charged", operation)
	if err != nil {
		return OperationReceipt{}, err
	}
	allowance, err := rowAmount(row, "allowance_amount", operation)
	if err != nil {
		return OperationReceipt{}, err
	}
	status, err := requiredRowText(row, "status", operation)
	if err != nil {
		return OperationReceipt{}, err
	}
	expires, err := optionalRowTime(row, "expires_at", operation)
	if err != nil {
		return OperationReceipt{}, err
	}
	return OperationReceipt{Kind: kind, ReceiptID: id, Operation: name, Requested: requested,
		Charged: charged, AllowanceAmount: allowance, Status: status, ExpiresAt: expires,
		LedgerEntryID: optionalRowText(row, "ledger_entry_id"), UsageChargeID: optionalRowText(row, "usage_charge_id")}, nil
}

// GetLedgerEntry returns a ledger entry only when it belongs to userID.
func (s *PostgresStore) GetLedgerEntry(ctx context.Context, userID, entryID string) (result *LedgerEntry, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return nil, err
	}
	entryID, err = requireText(entryID, "ledger entry ID")
	if err != nil {
		return nil, err
	}
	return rpcOptionalRow(ctx, s, "get_ledger_entry", func(row map[string]any) (*LedgerEntry, error) {
		if row == nil {
			return nil, nil
		}
		item, err := ledgerEntryFromRow(row, "get_ledger_entry")
		if err != nil {
			return nil, err
		}
		return &item, nil
	}, userID, entryID)
}

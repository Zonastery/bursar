package bursar

import (
	"context"
	"encoding/json"
)

func catalogRevisionFromRow(row map[string]any, operation string) (CatalogRevision, error) {
	id, err := requiredRowText(row, "id", operation)
	if err != nil {
		return CatalogRevision{}, err
	}
	version, err := rowInt(row, "revision_no", operation)
	if err != nil {
		return CatalogRevision{}, err
	}
	config, err := jsonMap(rowValue(row, "source_document"), operation+".source_document")
	if err != nil {
		return CatalogRevision{}, err
	}
	if config == nil {
		return CatalogRevision{}, NewStoreError(operation+" returned an empty catalog document", ErrorOptions{})
	}
	return CatalogRevision{ID: id, Config: config, Version: version}, nil
}

func defaultCatalogRollout(rollout CatalogRollout) map[string]any {
	plans := make(map[string]any, len(rollout.Plans))
	for key, policy := range rollout.Plans {
		plans[key] = map[string]any{
			"effective":      policy.Effective,
			"include_pinned": policy.IncludePinned,
		}
	}
	return map[string]any{"plans": plans}
}

// GetActiveCatalog returns the tenant's active catalog revision, if any.
func (s *PostgresStore) GetActiveCatalog(ctx context.Context) (result *CatalogRevision, err error) {
	return rpcOptionalRow(ctx, s, "active_catalog_revision", func(row map[string]any) (*CatalogRevision, error) {
		if row == nil {
			return nil, nil
		}
		item, err := catalogRevisionFromRow(row, "active_catalog_revision")
		if err != nil {
			return nil, err
		}
		return &item, nil
	})
}

// PublishAndActivateCatalog stores a validated catalog document and atomically
// moves the tenant's active revision to it.
func (s *PostgresStore) PublishAndActivateCatalog(ctx context.Context, config map[string]any, label string, rollout CatalogRollout) (string, error) {
	return s.publishCatalog(ctx, config, label, true, rollout)
}

// PublishCatalogDraft stores an inactive catalog revision without changing the
// active catalog.
func (s *PostgresStore) PublishCatalogDraft(ctx context.Context, config map[string]any, label string) (string, error) {
	return s.publishCatalog(ctx, config, label, false, CatalogRollout{})
}

func (s *PostgresStore) publishCatalog(ctx context.Context, config map[string]any, label string, activate bool, rollout CatalogRollout) (string, error) {
	if config == nil {
		return "", errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "catalog config is required")
	}
	parsed, err := LoadConfigFromMapWithEnvironment(config, string(s.providerEnvironment))
	if err != nil {
		return "", err
	}
	config = scopeScalarProviderBindings(CanonicalParsedBursarConfigDict(parsed), string(s.providerEnvironment))
	if _, err := json.Marshal(config); err != nil {
		return "", NewError("catalog config must be JSON serializable", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest, Cause: err})
	}
	document := defaultCatalogRollout(rollout)
	if _, err := json.Marshal(document); err != nil {
		return "", NewError("catalog rollout must be JSON serializable", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest, Cause: err})
	}
	return rpcRow(ctx, s, "publish_and_activate_catalog", func(row map[string]any) (string, error) {
		return requiredRowText(row, "revision_id", "publish_and_activate_catalog")
	}, 1, config, nullableText(label), activate, document)
}

// GetCatalogHistory lists catalog revision summaries newest first.
func (s *PostgresStore) GetCatalogHistory(ctx context.Context) (result []CatalogRevisionSummary, err error) {
	err = s.withTx(ctx, func(ctx context.Context, tx *PostgresTransaction) error {
		rows, err := tx.Query(ctx, `SELECT id, revision_no, label, status, created_at
			FROM bursar.catalog_history ORDER BY revision_no DESC LIMIT 500`)
		if err != nil {
			return err
		}
		result, err = catalogRevisionSummariesFromRows(rows)
		return err
	})
	return result, err
}

func catalogRevisionSummariesFromRows(rows []map[string]any) ([]CatalogRevisionSummary, error) {
	result := make([]CatalogRevisionSummary, 0, len(rows))
	for _, row := range rows {
		id, err := requiredRowText(row, "id", "catalog_history")
		if err != nil {
			return nil, err
		}
		version, err := rowInt(row, "revision_no", "catalog_history")
		if err != nil {
			return nil, err
		}
		createdAt, err := rowTime(row, "created_at", "catalog_history")
		if err != nil {
			return nil, err
		}
		result = append(result, CatalogRevisionSummary{ID: id, Version: version, Label: optionalRowText(row, "label"), Active: optionalRowText(row, "status") == "active", CreatedAt: createdAt})
	}
	return result, nil
}

// GetCatalogRevision reads a historical revision by version number.
func (s *PostgresStore) GetCatalogRevision(ctx context.Context, version int) (result *CatalogRevision, err error) {
	if version < 1 {
		return nil, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "catalog version must be positive")
	}
	err = s.withTx(ctx, func(ctx context.Context, tx *PostgresTransaction) error {
		rows, err := tx.Query(ctx, `SELECT id, revision_no, label, status, created_at, source_document
			FROM bursar.catalog_history WHERE revision_no = $1::bigint`, version)
		if err != nil {
			return err
		}
		row := rowOptional(rows)
		if row == nil {
			return nil
		}
		revision, err := catalogRevisionFromRow(row, "catalog_history")
		if err != nil {
			return err
		}
		result = &revision
		return nil
	})
	return result, err
}

// ActivateCatalogRevision switches the active catalog to a historical revision.
func (s *PostgresStore) ActivateCatalogRevision(ctx context.Context, version int, rollout CatalogRollout) (result string, err error) {
	if version < 1 {
		return "", errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "catalog version must be positive")
	}
	document := defaultCatalogRollout(rollout)
	if _, err = json.Marshal(document); err != nil {
		return "", NewError("catalog rollout must be JSON serializable", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest, Cause: err})
	}
	return rpcRow(ctx, s, "activate_catalog_revision", func(row map[string]any) (string, error) {
		revision, err := catalogRevisionFromRow(row, "activate_catalog_revision")
		return revision.ID, err
	}, version, document)
}

func optionalRowInt(row map[string]any, key, operation string) (*int, error) {
	if rowValue(row, key) == nil {
		return nil, nil
	}
	value, err := rowInt(row, key, operation)
	if err != nil {
		return nil, err
	}
	return &value, nil
}

func entitlementMap(value any, operation string) (map[string]Entitlement, error) {
	mapped, err := jsonMap(value, operation+".entitlements")
	if err != nil {
		return nil, err
	}
	if mapped == nil {
		return map[string]Entitlement{}, nil
	}
	result := make(map[string]Entitlement, len(mapped))
	for feature, raw := range mapped {
		if document, ok := raw.(map[string]any); ok {
			result[feature] = Entitlement{Value: document["value"]}
			continue
		}
		if document, err := jsonMap(raw, operation+".entitlements."+feature); err == nil && document != nil {
			result[feature] = Entitlement{Value: document["value"]}
			continue
		}
		return nil, NewStoreError(operation+" returned an invalid entitlement", ErrorOptions{})
	}
	return result, nil
}

func admissionPolicy(row map[string]any, operation string) (*PlanAdmissionPolicy, error) {
	maxInFlight, err := optionalRowInt(row, "admission_max_in_flight", operation)
	if err != nil {
		return nil, err
	}
	operationsDocument, err := jsonMap(rowValue(row, "operation_admission"), operation+".operation_admission")
	if err != nil {
		return nil, err
	}
	deferredDocument, err := jsonMap(rowValue(row, "deferred_settlement"), operation+".deferred_settlement")
	if err != nil {
		return nil, err
	}
	deferred := make(map[string]string, len(deferredDocument))
	for key, raw := range deferredDocument {
		feature, ok := raw.(string)
		if !ok || feature == "" {
			return nil, NewStoreError(operation+" returned an invalid deferred settlement policy", ErrorOptions{})
		}
		deferred[key] = feature
	}
	if maxInFlight == nil && len(operationsDocument) == 0 && len(deferred) == 0 {
		return nil, nil
	}
	operations := make(map[string]PlanAdmissionOperation, len(operationsDocument))
	for key, raw := range operationsDocument {
		policy, ok := raw.(map[string]any)
		if !ok {
			policy, err = jsonMap(raw, operation+".operation_admission."+key)
			if err != nil {
				return nil, err
			}
		}
		if policy == nil {
			return nil, NewStoreError(operation+" returned an invalid admission policy", ErrorOptions{})
		}
		limit, err := optionalRowInt(policy, "max_in_flight", operation)
		if err != nil {
			return nil, err
		}
		operations[key] = PlanAdmissionOperation{MaxInFlight: limit}
	}
	return &PlanAdmissionPolicy{MaxInFlight: maxInFlight, Operations: operations, DeferredSettlement: deferred}, nil
}

func userPlanFromRow(userID string, row map[string]any) (GetUserPlanResult, error) {
	if row == nil {
		return GetUserPlanResult{UserID: userID, Entitlements: map[string]Entitlement{}, AllowedOperations: []string{}}, nil
	}
	allowanceAmount, err := optionalRowAmount(row, "credit_allowance_amount", "get_subject_plan")
	if err != nil {
		return GetUserPlanResult{}, err
	}
	var allowance *PlanAllowancePolicy
	if allowanceAmount != nil {
		priority, err := rowInt(row, "credit_allowance_priority", "get_subject_plan")
		if err != nil {
			return GetUserPlanResult{}, err
		}
		resetCount, err := rowInt(row, "credit_allowance_reset_count", "get_subject_plan")
		if err != nil {
			return GetUserPlanResult{}, err
		}
		resetUnit, err := requiredRowText(row, "credit_allowance_reset_unit", "get_subject_plan")
		if err != nil {
			return GetUserPlanResult{}, err
		}
		resetAnchor, err := requiredRowText(row, "credit_allowance_reset_anchor", "get_subject_plan")
		if err != nil {
			return GetUserPlanResult{}, err
		}
		resetTimezone, err := requiredRowText(row, "credit_allowance_reset_timezone", "get_subject_plan")
		if err != nil {
			return GetUserPlanResult{}, err
		}
		allowance = &PlanAllowancePolicy{Amount: *allowanceAmount, Priority: priority, ResetUnit: resetUnit, ResetCount: resetCount, ResetAnchor: resetAnchor, ResetTimezone: resetTimezone}
	}
	entitlements, err := entitlementMap(rowValue(row, "entitlements"), "get_subject_plan")
	if err != nil {
		return GetUserPlanResult{}, err
	}
	operations, err := stringSlice(rowValue(row, "allowed_operations"), "get_subject_plan.allowed_operations")
	if err != nil {
		return GetUserPlanResult{}, err
	}
	admission, err := admissionPolicy(row, "get_subject_plan")
	if err != nil {
		return GetUserPlanResult{}, err
	}
	var creditPolicy *PlanCreditPolicy
	if creditPolicyType := optionalRowText(row, "credit_policy_type"); creditPolicyType != "" {
		limit, err := optionalRowAmount(row, "credit_limit", "get_subject_plan")
		if err != nil {
			return GetUserPlanResult{}, err
		}
		creditPolicy = &PlanCreditPolicy{Type: creditPolicyType, CreditLimit: limit}
	}
	planAssignedAt, err := optionalRowTime(row, "plan_assigned_at", "get_subject_plan")
	if err != nil {
		return GetUserPlanResult{}, err
	}
	planEndsAt, err := optionalRowTime(row, "plan_assignment_ends_at", "get_subject_plan")
	if err != nil {
		return GetUserPlanResult{}, err
	}
	pinned, err := rowBool(row, "catalog_revision_pinned", "get_subject_plan")
	if err != nil {
		return GetUserPlanResult{}, err
	}
	version, err := optionalRowInt(row, "catalog_revision_no", "get_subject_plan")
	if err != nil {
		return GetUserPlanResult{}, err
	}
	return GetUserPlanResult{
		UserID:                optionalRowText(row, "user_id"),
		PlanID:                optionalRowText(row, "plan_id"),
		PlanKey:               optionalRowText(row, "plan_key"),
		PlanLabel:             optionalRowText(row, "plan_label"),
		Allowance:             allowance,
		Entitlements:          entitlements,
		RateCard:              optionalRowText(row, "rate_card"),
		CreditPolicy:          creditPolicy,
		Admission:             admission,
		AllowedOperations:     operations,
		OperationAccess:       optionalRowText(row, "operation_access"),
		PlanAssignedAt:        planAssignedAt,
		PlanAssignmentEndsAt:  planEndsAt,
		AssignmentSourceType:  optionalRowText(row, "assignment_source_type"),
		AssignmentSourceID:    optionalRowText(row, "assignment_source_id"),
		CatalogRevisionPinned: pinned,
		CatalogVersion:        version,
	}, nil
}

// GetUserPlan returns the subject's effective plan projection or a stable
// empty-plan result when no assignment exists.
func (s *PostgresStore) GetUserPlan(ctx context.Context, userID string) (result GetUserPlanResult, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	return rpcOptionalRow(ctx, s, "get_subject_plan", func(row map[string]any) (GetUserPlanResult, error) {
		result, err := userPlanFromRow(userID, row)
		if result.UserID == "" {
			result.UserID = userID
		}
		return result, err
	}, userID)
}

// CheckFeature asks the public entitlement projection rather than inspecting
// config in memory, preserving the database's plan-revision semantics.
func (s *PostgresStore) CheckFeature(ctx context.Context, userID, feature string) (result CheckFeatureResult, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	feature, err = requireText(feature, "feature")
	if err != nil {
		return result, err
	}
	return rpcRows(ctx, s, "get_subject_entitlements", func(rows []map[string]any) (CheckFeatureResult, error) {
		result := CheckFeatureResult{UserID: userID, Feature: feature}
		for _, row := range rows {
			if optionalRowText(row, "feature_key") != feature {
				continue
			}
			value, err := jsonValue(row["feature_value"], "get_subject_entitlements.feature_value")
			if err != nil {
				return result, err
			}
			result.Value = value
			result.HasFeature = value != nil && value != false
			break
		}
		return result, nil
	}, userID)
}

// SetUserPlan assigns a tenant subject to a catalog plan.
func (s *PostgresStore) SetUserPlan(ctx context.Context, userID, planKey string, options SetUserPlanOptions) (result SetUserPlanResult, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	planKey, err = requireText(planKey, "plan key")
	if err != nil {
		return result, err
	}
	return rpcRow(ctx, s, "set_subject_plan", func(row map[string]any) (SetUserPlanResult, error) {
		return setUserPlanResultFromRow(userID, row)
	}, userID, planKey, nullableTime(options.PlanAssignedAt))
}

func setUserPlanResultFromRow(userID string, row map[string]any) (SetUserPlanResult, error) {
	assignedAt, err := rowTime(row, "plan_assigned_at", "set_subject_plan")
	if err != nil {
		return SetUserPlanResult{}, err
	}
	return SetUserPlanResult{UserID: userID, PlanID: optionalRowText(row, "plan_id"), PlanKey: optionalRowText(row, "plan_key"), PlanAssignedAt: assignedAt, AssignmentState: optionalRowText(row, "assignment_state")}, nil
}

// UnsetUserPlan removes an assignment through the public unassign RPC.
func (s *PostgresStore) UnsetUserPlan(ctx context.Context, userID string) (result UnsetUserPlanResult, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	return rpcScalar(ctx, s, "unassign_plan", func(value any, name string) (UnsetUserPlanResult, error) {
		removed, err := scalarBool(value, name)
		if err != nil {
			return UnsetUserPlanResult{}, err
		}
		if !removed {
			return UnsetUserPlanResult{}, NewStoreError("unassign_plan returned false", ErrorOptions{})
		}
		return UnsetUserPlanResult{UserID: userID}, nil
	}, userID, "sdk_unassignment")
}

// SetPlanRevisionPin pins or unpins the current assignment's catalog revision.
func (s *PostgresStore) SetPlanRevisionPin(ctx context.Context, userID string, pinned bool) (result bool, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return false, err
	}
	return rpcScalar(ctx, s, "set_plan_revision_pin", scalarBool, userID, pinned)
}

// ApplyDuePlanChanges advances a bounded batch of scheduled plan changes.
func (s *PostgresStore) ApplyDuePlanChanges(ctx context.Context, limit int) (result int, err error) {
	limit, err = requireBoundedLimit(limit, 100, maxMaintenanceBatchSize, "plan change limit")
	if err != nil {
		return 0, err
	}
	return rpcScalar(ctx, s, "apply_due_plan_assignment_changes", scalarInt, limit)
}

// StartPlanMigration creates a resumable server-side migration.
func (s *PostgresStore) StartPlanMigration(ctx context.Context, fromPlanID, toPlanID string) (result PlanMigrationStartResult, err error) {
	if fromPlanID != "" {
		fromPlanID, err = requireText(fromPlanID, "source plan ID")
		if err != nil {
			return result, err
		}
	}
	toPlanID, err = requireText(toPlanID, "target plan ID")
	if err != nil {
		return result, err
	}
	return rpcRow(ctx, s, "start_plan_migration", planMigrationStartFromRow, nullableText(fromPlanID), toPlanID)
}

func planMigrationStartFromRow(row map[string]any) (PlanMigrationStartResult, error) {
	value, err := firstScalar(row, "start_plan_migration")
	if err != nil {
		return PlanMigrationStartResult{}, err
	}
	migrationID, ok := textValue(value)
	if !ok {
		return PlanMigrationStartResult{}, NewStoreError("start_plan_migration returned an invalid migration ID", ErrorOptions{})
	}
	migrationID, err = normalizeTenantID(migrationID)
	if err != nil {
		return PlanMigrationStartResult{}, NewStoreError("start_plan_migration returned an invalid migration ID", ErrorOptions{Cause: err, Indeterminate: true})
	}
	return PlanMigrationStartResult{MigrationID: migrationID}, nil
}

// MigratePlanBatch advances one bounded migration batch.
func (s *PostgresStore) MigratePlanBatch(ctx context.Context, migrationID string, batchSize int) (result PlanMigrationBatchResult, err error) {
	migrationID, err = requireText(migrationID, "migration ID")
	if err != nil {
		return result, err
	}
	batchSize, err = requireBoundedLimit(batchSize, 100, maxMaintenanceBatchSize, "migration batch size")
	if err != nil {
		return result, err
	}
	return rpcRow(ctx, s, "migrate_plan_batch", planMigrationBatchFromRow, migrationID, batchSize)
}

func planMigrationBatchFromRow(row map[string]any) (PlanMigrationBatchResult, error) {
	migrated, err := rowInt(row, "migrated", "migrate_plan_batch")
	if err != nil {
		return PlanMigrationBatchResult{}, err
	}
	done, err := rowBool(row, "done", "migrate_plan_batch")
	if err != nil {
		return PlanMigrationBatchResult{}, err
	}
	return PlanMigrationBatchResult{Migrated: migrated, Done: done, NextCursor: optionalRowText(row, "next_cursor")}, nil
}

// GetQuotaState retrieves current quota windows for a subject.
func (s *PostgresStore) GetQuotaState(ctx context.Context, userID, quotaKey string) (result []QuotaState, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return nil, err
	}
	return rpcRows(ctx, s, "get_subject_quota_state", quotaStatesFromRows, userID, nullableText(quotaKey))
}

func quotaStatesFromRows(rows []map[string]any) ([]QuotaState, error) {
	result := make([]QuotaState, 0, len(rows))
	for _, row := range rows {
		limit, err := rowAmount(row, "quota_limit", "get_subject_quota_state")
		if err != nil {
			return nil, err
		}
		consumed, err := rowAmount(row, "consumed", "get_subject_quota_state")
		if err != nil {
			return nil, err
		}
		reserved, err := rowAmount(row, "reserved", "get_subject_quota_state")
		if err != nil {
			return nil, err
		}
		remaining, err := rowAmount(row, "remaining", "get_subject_quota_state")
		if err != nil {
			return nil, err
		}
		overage, err := rowAmount(row, "overage", "get_subject_quota_state")
		if err != nil {
			return nil, err
		}
		windowStart, err := rowTime(row, "window_start", "get_subject_quota_state")
		if err != nil {
			return nil, err
		}
		windowEnd, err := rowTime(row, "window_end", "get_subject_quota_state")
		if err != nil {
			return nil, err
		}
		emitAt, err := floatSlice(rowValue(row, "emit_at_percent"), "get_subject_quota_state.emit_at_percent")
		if err != nil {
			return nil, err
		}
		result = append(result, QuotaState{UserID: optionalRowText(row, "user_id"), QuotaKey: optionalRowText(row, "quota_key"), Operation: optionalRowText(row, "operation_key"), Measure: optionalRowText(row, "measure_key"), Limit: limit, Consumed: consumed, Reserved: reserved, Remaining: remaining, Overage: overage, Enforcement: optionalRowText(row, "enforcement"), WindowStart: windowStart, WindowEnd: windowEnd, EmitAtPercent: emitAt})
	}
	return result, nil
}

// CheckAllowance returns the database-owned active allowance window, if any.
func (s *PostgresStore) CheckAllowance(ctx context.Context, userID string) (result *AllowanceResult, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return nil, err
	}
	return rpcOptionalRow(ctx, s, "get_subject_allowance", allowanceFromRow, userID)
}

func allowanceFromRow(row map[string]any) (*AllowanceResult, error) {
	if row == nil {
		return nil, nil
	}
	remaining, err := rowAmount(row, "allowance_remaining", "get_subject_allowance")
	if err != nil {
		return nil, err
	}
	periodStart, err := rowTime(row, "period_start", "get_subject_allowance")
	if err != nil {
		return nil, err
	}
	periodEnd, err := rowTime(row, "period_end", "get_subject_allowance")
	if err != nil {
		return nil, err
	}
	return &AllowanceResult{PlanID: optionalRowText(row, "plan_id"), AllowanceRemaining: remaining, PeriodStart: periodStart, PeriodEnd: periodEnd}, nil
}

// ListQuotaEvents returns a stable tenant-scoped history of quota events.
func (s *PostgresStore) ListQuotaEvents(ctx context.Context, userID string, options ListQuotaEventsOptions) (result []QuotaEvent, err error) {
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return nil, err
	}
	limit, err := requireBoundedLimit(options.Limit, 100, maxPageSize, "quota event limit")
	if err != nil {
		return nil, err
	}
	if options.AfterID != "" && options.After == nil {
		return nil, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "quota event after ID requires an after timestamp")
	}
	return rpcRows(ctx, s, "list_subject_quota_events", quotaEventsFromRows,
		userID, nullableTime(options.After), limit, nullableText(options.IdempotencyKey),
		nullableText(options.AfterID),
	)
}

func quotaEventsFromRows(rows []map[string]any) ([]QuotaEvent, error) {
	result := make([]QuotaEvent, 0, len(rows))
	for _, row := range rows {
		createdAt, err := rowTime(row, "created_at", "list_subject_quota_events")
		if err != nil {
			return nil, err
		}
		var threshold *float64
		if raw := rowValue(row, "threshold_percent"); raw != nil {
			values, err := floatSlice([]any{raw}, "list_subject_quota_events.threshold_percent")
			if err != nil {
				return nil, err
			}
			threshold = &values[0]
		}
		result = append(result, QuotaEvent{EventID: optionalRowText(row, "event_id"), QuotaKey: optionalRowText(row, "quota_key"), Operation: optionalRowText(row, "operation_key"), Measure: optionalRowText(row, "measure_key"), EventType: optionalRowText(row, "event_type"), ThresholdPercent: threshold, IdempotencyKey: optionalRowText(row, "idempotency_key"), UsageChargeID: optionalRowText(row, "usage_charge_id"), CreatedAt: createdAt})
	}
	return result, nil
}

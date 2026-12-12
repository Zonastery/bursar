package bursar

import (
	"context"
	"strings"
)

// CreateTeam creates an idempotent shared balance owned by ownerUserID.
func (s *PostgresStore) CreateTeam(ctx context.Context, ownerUserID, name string, options CreateTeamOptions) (result CreateTeamResult, err error) {
	ownerUserID, err = requireText(ownerUserID, "team owner user ID")
	if err != nil {
		return result, err
	}
	name, err = requireText(name, "team name")
	if err != nil {
		return result, err
	}
	idempotencyKey, err := requireStableKey(options.IdempotencyKey, "team creation idempotency key")
	if err != nil {
		return result, err
	}
	if _, err = requireNonNegativeAmount(options.InitialBalance, "team initial balance"); err != nil {
		return result, err
	}
	return rpcRow(ctx, s, "create_team", createTeamResultFromRow, ownerUserID, name, idempotencyKey, amountArgument(options.InitialBalance))
}

func createTeamResultFromRow(row map[string]any) (CreateTeamResult, error) {
	teamID, err := requiredRowText(row, "team_id", "create_team")
	if err != nil {
		return CreateTeamResult{}, err
	}
	name, err := requiredRowText(row, "name", "create_team")
	if err != nil {
		return CreateTeamResult{}, err
	}
	idempotent, err := rowBool(row, "idempotent", "create_team")
	if err != nil {
		return CreateTeamResult{}, err
	}
	return CreateTeamResult{TeamID: teamID, Name: name, Idempotent: idempotent}, nil
}

// GetTeamBalance returns nil for a missing team.
func (s *PostgresStore) GetTeamBalance(ctx context.Context, teamID string) (result *TeamBalanceResult, err error) {
	teamID, err = requireText(teamID, "team ID")
	if err != nil {
		return nil, err
	}
	return rpcOptionalRow(ctx, s, "get_team_balance", teamBalanceFromRow, teamID)
}

func teamBalanceFromRow(row map[string]any) (*TeamBalanceResult, error) {
	if row == nil {
		return nil, nil
	}
	balance, err := rowAmount(row, "balance", "get_team_balance")
	if err != nil {
		return nil, err
	}
	memberCount, err := rowInt(row, "member_count", "get_team_balance")
	if err != nil {
		return nil, err
	}
	return &TeamBalanceResult{TeamID: optionalRowText(row, "team_id"), Name: optionalRowText(row, "name"), Balance: balance, MemberCount: memberCount}, nil
}

// AddTeamMember assigns a role and optional per-member spending cap.
func (s *PostgresStore) AddTeamMember(ctx context.Context, teamID, userID string, options AddTeamMemberOptions) (result AddTeamMemberResult, err error) {
	teamID, err = requireText(teamID, "team ID")
	if err != nil {
		return result, err
	}
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	role := options.Role
	if role == "" {
		role = TeamRoleMember
	}
	if role != TeamRoleOwner && role != TeamRoleAdmin && role != TeamRoleMember {
		return result, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "team role is invalid")
	}
	if options.SpendCap != nil && options.SpendCap.IsNegative() {
		return result, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "team spend cap must not be negative")
	}
	var spendCap any
	if options.SpendCap != nil {
		spendCap = amountArgument(*options.SpendCap)
	}
	return rpcRow(ctx, s, "change_team_member", func(row map[string]any) (AddTeamMemberResult, error) {
		return addTeamMemberResultFromRow(teamID, userID, role, row)
	}, teamID, userID, "set", string(role), spendCap)
}

func addTeamMemberResultFromRow(teamID, userID string, role TeamRole, row map[string]any) (AddTeamMemberResult, error) {
	value, err := firstScalar(row, "change_team_member")
	if err != nil {
		return AddTeamMemberResult{}, err
	}
	added, err := scalarBool(value, "change_team_member")
	if err != nil {
		return AddTeamMemberResult{}, err
	}
	if !added {
		return AddTeamMemberResult{}, NewStoreError("change_team_member returned false", ErrorOptions{})
	}
	return AddTeamMemberResult{TeamID: teamID, UserID: userID, Role: role}, nil
}

// GetTeamMembers returns current membership and per-member usage totals.
func (s *PostgresStore) GetTeamMembers(ctx context.Context, teamID string) (result []TeamMember, err error) {
	teamID, err = requireText(teamID, "team ID")
	if err != nil {
		return nil, err
	}
	return rpcRows(ctx, s, "list_team_members", teamMembersFromRows, teamID)
}

func teamMembersFromRows(rows []map[string]any) ([]TeamMember, error) {
	result := make([]TeamMember, 0, len(rows))
	for _, row := range rows {
		spendCap, err := optionalRowAmount(row, "spend_cap", "list_team_members")
		if err != nil {
			return nil, err
		}
		totalSpent, err := rowAmount(row, "total_spent", "list_team_members")
		if err != nil {
			return nil, err
		}
		role := TeamRole(optionalRowText(row, "role"))
		if role != TeamRoleOwner && role != TeamRoleAdmin && role != TeamRoleMember {
			return nil, NewStoreError("list_team_members returned an invalid role", ErrorOptions{})
		}
		result = append(result, TeamMember{UserID: optionalRowText(row, "user_id"), Role: role, SpendCap: spendCap, TotalSpent: totalSpent})
	}
	return result, nil
}

// RemoveTeamMember returns false when the member is absent or the final owner.
func (s *PostgresStore) RemoveTeamMember(ctx context.Context, teamID, userID string) (result bool, err error) {
	teamID, err = requireText(teamID, "team ID")
	if err != nil {
		return false, err
	}
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return false, err
	}
	return rpcScalar(ctx, s, "change_team_member", scalarBool, teamID, userID, "remove")
}

// DeductTeam atomically charges a team balance on behalf of a member.
func (s *PostgresStore) DeductTeam(ctx context.Context, teamID, userID string, amount Amount, options TeamDeductionOptions) (result TeamDeductionResult, err error) {
	teamID, err = requireText(teamID, "team ID")
	if err != nil {
		return result, err
	}
	userID, err = requireText(userID, "user ID")
	if err != nil {
		return result, err
	}
	if _, err = requireNonNegativeAmount(amount, "team deduct"); err != nil {
		return result, err
	}
	idempotencyKey, err := requireStableKey(options.IdempotencyKey, "team deduct idempotency key")
	if err != nil {
		return result, err
	}
	operation := strings.TrimSpace(options.Operation)
	if operation == "" {
		if value, ok := options.Metadata["operation"].(string); ok {
			operation = strings.TrimSpace(value)
		}
		if operation == "" {
			operation = "team_usage"
		}
	}
	_, err = requireText(operation, "team operation")
	if err != nil {
		return result, err
	}
	meta := options.Metadata.Clone()
	if meta == nil {
		meta = CreditMetadata{}
	}
	meta["idempotency_key"] = idempotencyKey
	metadata, err := marshalCreditMetadata(meta)
	if err != nil {
		return result, err
	}
	return rpcRow(ctx, s, "deduct_team", func(row map[string]any) (TeamDeductionResult, error) {
		return teamDeductionResultFromRow(amount, row)
	},
		teamID, userID, amountArgument(amount), idempotencyKey, operation, metadata,
		expectedPlanID(options.ExpectedPricing), expectedCatalogVersion(options.ExpectedPricing),
	)
}

func teamDeductionResultFromRow(requested Amount, row map[string]any) (TeamDeductionResult, error) {
	committed, err := rowAmount(row, "amount", "deduct_team")
	if err != nil {
		return TeamDeductionResult{}, err
	}
	balanceAfter, err := optionalRowAmount(row, "balance_after", "deduct_team")
	if err != nil {
		return TeamDeductionResult{}, err
	}
	idempotent, err := rowBool(row, "replayed", "deduct_team")
	if err != nil {
		return TeamDeductionResult{}, err
	}
	errorCode := optionalRowText(row, "error_code")
	requested = QuantizeMoney(requested)
	if errorCode == "" && !committed.Equal(requested) {
		return TeamDeductionResult{}, NewStoreError("deduct_team amount differs from request", ErrorOptions{})
	}
	return TeamDeductionResult{EntryID: optionalRowText(row, "entry_id"), TeamID: optionalRowText(row, "team_id"), UserID: optionalRowText(row, "subject_id"), Amount: committed, TeamBalanceAfter: balanceAfter, Idempotent: idempotent, ErrorCode: errorCode}, nil
}

// VerifyRuntime checks the configured usage backend and optional tenant slug
// in the same tenant-bound transaction used for startup.
func (s *PostgresStore) VerifyRuntime(ctx context.Context, tenantSlug string) error {
	return s.withTx(ctx, func(ctx context.Context, tx *PostgresTransaction) error {
		rows, err := tx.Query(ctx, `SELECT bursar.check_usage_backend(),
			($1::text = '' OR bursar.tenant_slug_matches($1)) AS matches`, tenantSlug)
		if err != nil {
			return err
		}
		if len(rows) != 1 || rows[0]["matches"] != true {
			return errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "tenant slug %q does not match the configured tenant ID", tenantSlug)
		}
		return nil
	})
}

// WithUsageBackend holds the tenant cutover fence while a projection is read.
func (s *PostgresStore) WithUsageBackend(ctx context.Context, backend string, read func() error) error {
	if s == nil || s.client == nil {
		return NewStoreError("PostgreSQL store is not initialized", ErrorOptions{})
	}
	return s.client.WithTx(ctx, func(ctx context.Context, tx *PostgresTransaction) error {
		if _, err := tx.Query(ctx, "SELECT bursar.check_usage_backend($1::text)", backend); err != nil {
			return err
		}
		return read()
	})
}

func expectedPlanID(expected *ExpectedPricing) any {
	if expected == nil {
		return nil
	}
	return nullableText(expected.PlanID)
}
func expectedCatalogVersion(expected *ExpectedPricing) any {
	if expected == nil {
		return nil
	}
	return expected.CatalogVersion
}

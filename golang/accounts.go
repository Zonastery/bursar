// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package bursar

import "context"

// AccountCreatedInput contains the stable application event identity for a
// newly created account. EventKey must remain the same across retries so grant
// programs cannot award credits twice.
type AccountCreatedInput struct {
	AccountID string
	EventKey  string
	Region    string
	Metadata  CreditMetadata
}

// AccountCreatedResult records the default plan assignment and grant awards
// resulting from a durable account-created event.
type AccountCreatedResult struct {
	AccountID    string
	PlanKey      string
	PlanAssigned bool
	Grants       []GrantProgramAwardResult
}

// AccountService applies the account-created lifecycle through the store.
type AccountService struct {
	store CreditStore
}

// AccountProvisioningStore performs signup assignment and grants atomically.
type AccountProvisioningStore interface {
	ProvisionSubjectAccount(context.Context, AccountCreatedInput) (AccountCreatedResult, error)
}

// NewAccountService constructs the account lifecycle capability.
func NewAccountService(store CreditStore) (*AccountService, error) {
	if store == nil {
		return nil, NewError("accounts require a credit store", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest})
	}
	return &AccountService{store: store}, nil
}

// OnAccountCreated assigns the active catalog's default plan only when the
// account has no plan, then runs each account_created grant program in stable
// key order. All grants carry the caller's durable event key.
func (s *AccountService) OnAccountCreated(ctx context.Context, input AccountCreatedInput) (AccountCreatedResult, error) {
	if s == nil || s.store == nil {
		return AccountCreatedResult{}, NewError("account service is not initialized", ErrorOptions{Code: ErrorCodeStoreClosed, Category: ErrorCategoryUnavailable})
	}
	accountID, err := requireText(input.AccountID, "account ID")
	if err != nil {
		return AccountCreatedResult{}, err
	}
	eventKey, err := requireStableKey(input.EventKey, "account-created event key")
	if err != nil {
		return AccountCreatedResult{}, err
	}
	store, ok := s.store.(AccountProvisioningStore)
	if !ok {
		return AccountCreatedResult{}, NewError("account provisioning is not supported by this store", ErrorOptions{Code: ErrorCodeCapabilityNotSupported, Category: ErrorCategoryInvalidRequest})
	}
	input.AccountID, input.EventKey, input.Metadata = accountID, eventKey, input.Metadata.Clone()
	return RetryBursarOperation(ctx, func(ctx context.Context) (AccountCreatedResult, error) {
		return store.ProvisionSubjectAccount(ctx, input)
	})
}

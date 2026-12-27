// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package bursar

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"sort"
	"strings"
	"time"
	"unicode/utf16"
)

// PostgresStore implements the durable checkout-intent boundary used by
// CommerceService. It delegates every state transition to the existing SQL
// functions, including catalog/provider-reference eligibility checks.
var _ CommerceStore = (*PostgresStore)(nil)

// ClaimCheckoutDispatch reserves the sole dispatch of a non-idempotent checkout.
func (s *PostgresStore) ClaimCheckoutDispatch(ctx context.Context, intentID string) (bool, error) {
	intent, err := postgresUUID(intentID, "checkout intent ID")
	if err != nil {
		return false, err
	}
	return rpcScalar(ctx, s, "claim_checkout_dispatch", scalarBool, intent)
}

// CheckoutSessionMatches verifies the checkout binding under the tenant and
// environment scope before accepting a provider-supplied account reference.
func (s *PostgresStore) CheckoutSessionMatches(ctx context.Context, intentID, accountID, provider, sessionID string) (bool, error) {
	intent, err := postgresUUID(intentID, "checkout intent ID")
	if err != nil {
		return false, err
	}
	account, err := postgresUUID(accountID, "checkout account ID")
	if err != nil {
		return false, err
	}
	return rpcScalar(ctx, s, "checkout_session_matches", scalarBool, intent, account, provider, sessionID)
}

// CreateOrGetCheckoutIntent creates or replays one catalog-bound checkout
// intent. The request digest follows the shared Python/JavaScript contract so
// a stable operation key can safely resume across SDKs.
func (s *PostgresStore) CreateOrGetCheckoutIntent(ctx context.Context, input CheckoutIntentCreate) (intent CheckoutIntent, err error) {
	if s == nil || s.client == nil {
		return intent, NewStoreError("PostgreSQL commerce store is closed", ErrorOptions{Code: ErrorCodeStoreClosed})
	}
	if input.SubjectID, err = requireText(input.SubjectID, "checkout subject ID"); err != nil {
		return intent, err
	}
	if input.AccountID, err = requireText(input.AccountID, "checkout account ID"); err != nil {
		return intent, err
	}
	if input.Provider, err = requireText(input.Provider, "checkout provider"); err != nil {
		return intent, err
	}
	if input.IdempotencyKey, err = requireStableKey(input.IdempotencyKey, "checkout idempotency key"); err != nil {
		return intent, err
	}
	if input.CheckoutKind != "subscription" && input.CheckoutKind != "credit_topup" {
		return intent, NewError("checkout kind must be subscription or credit_topup", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest})
	}
	if input.ProductKey, err = requireText(input.ProductKey, "checkout product key"); err != nil {
		return intent, err
	}
	if input.Quantity < 1 {
		return intent, NewError("checkout quantity must be positive", ErrorOptions{Code: ErrorCodeInvalidOfferQuantity, Category: ErrorCategoryInvalidRequest})
	}
	if input.ExpiresAt.IsZero() {
		input.ExpiresAt = time.Now().UTC().Add(24 * time.Hour)
	}
	if !input.ExpiresAt.After(time.Now().UTC()) {
		return intent, NewError("checkout expiration must be in the future", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest})
	}
	typedSubjectID, err := postgresUUID(input.SubjectID, "checkout subject ID")
	if err != nil {
		return intent, err
	}
	accountID := input.AccountID
	if accountID == "" {
		accountID = input.SubjectID
	}
	typedAccountID, err := postgresUUID(accountID, "checkout account ID")
	if err != nil {
		return intent, err
	}
	digest, err := checkoutRequestDigest(input)
	if err != nil {
		return intent, err
	}
	if input.RequestDigest != "" && !strings.EqualFold(input.RequestDigest, hex.EncodeToString(digest[:])) {
		return intent, NewError("checkout request digest does not match its resolved request", ErrorOptions{Code: ErrorCodeCheckoutConflict, Category: ErrorCategoryConflict})
	}
	expectedRevision, err := nullablePostgresUUID(input.ExpectedRevisionID, "checkout catalog revision ID")
	if err != nil {
		return intent, err
	}
	err = s.withTx(ctx, func(ctx context.Context, tx *PostgresTransaction) error {
		rows, callErr := tx.Call(
			ctx,
			"create_checkout_intent",
			typedSubjectID,
			input.Provider,
			input.IdempotencyKey,
			input.CheckoutKind,
			input.ProductKey,
			digest[:],
			input.ExpiresAt.UTC(),
			nullableText(strings.ToUpper(strings.TrimSpace(input.Region))),
			expectedRevision,
			typedAccountID,
			nullableText(input.ProviderCustomerID),
		)
		if callErr != nil {
			return callErr
		}
		loaded, loadErr := checkoutIntentFromRows(rows)
		if loadErr != nil {
			return loadErr
		}
		if loaded == nil {
			return NewStoreError("create_checkout_intent returned no intent", ErrorOptions{Indeterminate: true})
		}
		intent = *loaded
		if !strings.EqualFold(intent.RequestDigest, hex.EncodeToString(digest[:])) {
			return NewError("checkout operation key is already bound to a different request", ErrorOptions{Code: ErrorCodeCheckoutConflict, Category: ErrorCategoryConflict})
		}
		return nil
	})
	return intent, err
}

// UpdateCheckoutIntent advances a subject-scoped checkout intent after a
// provider session is created. Terminal state transitions are rejected by SQL.
func (s *PostgresStore) UpdateCheckoutIntent(ctx context.Context, intentID, subjectID string, update CheckoutIntentUpdate) (err error) {
	if s == nil || s.client == nil {
		return NewStoreError("PostgreSQL commerce store is closed", ErrorOptions{Code: ErrorCodeStoreClosed})
	}
	if intentID, err = requireText(intentID, "checkout intent ID"); err != nil {
		return err
	}
	if subjectID, err = requireText(subjectID, "checkout subject ID"); err != nil {
		return err
	}
	if update.Status != "" && update.Status != "open" && update.Status != "completed" && update.Status != "failed" && update.Status != "expired" {
		return NewError("invalid checkout intent status", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest})
	}
	typedIntentID, err := postgresUUID(intentID, "checkout intent ID")
	if err != nil {
		return err
	}
	return s.withTx(ctx, func(ctx context.Context, tx *PostgresTransaction) error {
		loaded, loadErr := s.checkoutIntent(ctx, tx, intentID, subjectID)
		if loadErr != nil {
			return loadErr
		}
		if loaded == nil {
			return NewError("checkout intent was not found", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
		}
		rows, callErr := tx.Call(ctx, "advance_checkout_intent", typedIntentID, nullableText(update.Status), nullableText(update.ProviderSessionID), nullableText(update.ProviderURL))
		if callErr != nil {
			return callErr
		}
		row, rowErr := rowRequired(rows, "advance_checkout_intent")
		if rowErr != nil {
			return rowErr
		}
		value, valueErr := firstScalar(row, "advance_checkout_intent")
		if valueErr != nil {
			return valueErr
		}
		advanced, valueErr := scalarBool(value, "advance_checkout_intent")
		if valueErr != nil {
			return valueErr
		}
		if !advanced {
			return NewError("checkout intent transition was rejected", ErrorOptions{Code: ErrorCodeCheckoutConflict, Category: ErrorCategoryConflict, Details: map[string]any{"checkout_intent_id": intentID}})
		}
		return nil
	})
}

// FindCheckoutIntent recovers the original immutable catalog for a checkout.
func (s *PostgresStore) FindCheckoutIntent(ctx context.Context, subjectID, operationKey, provider string) (intent *CheckoutIntent, catalog map[string]any, err error) {
	typedSubject, err := postgresUUID(subjectID, "checkout subject ID")
	if err != nil {
		return nil, nil, err
	}
	err = s.withTx(ctx, func(ctx context.Context, tx *PostgresTransaction) error {
		rows, callErr := tx.Query(ctx,
			"SELECT (result.intent).*, result.source_document FROM bursar.get_checkout_intent(NULL, $1::uuid, $2) AS result",
			typedSubject, operationKey)
		if callErr != nil {
			return callErr
		}
		if len(rows) == 0 {
			return nil
		}
		if len(rows) != 1 {
			return NewStoreError("checkout operation key matches multiple providers", ErrorOptions{})
		}
		catalog, callErr = jsonMap(rowValue(rows[0], "source_document"), "get_checkout_intent.source_document")
		if callErr != nil {
			return callErr
		}
		intent, callErr = checkoutIntentFromRows(rows)
		return callErr
	})
	return intent, catalog, err
}

// GetCheckoutIntent returns a subject-scoped intent, if it exists in the
// current tenant/provider environment.
func (s *PostgresStore) GetCheckoutIntent(ctx context.Context, intentID, subjectID string) (result *CheckoutIntent, err error) {
	if s == nil || s.client == nil {
		return nil, NewStoreError("PostgreSQL commerce store is closed", ErrorOptions{Code: ErrorCodeStoreClosed})
	}
	if intentID, err = requireText(intentID, "checkout intent ID"); err != nil {
		return nil, err
	}
	if subjectID, err = requireText(subjectID, "checkout subject ID"); err != nil {
		return nil, err
	}
	err = s.withTx(ctx, func(ctx context.Context, tx *PostgresTransaction) error {
		result, err = s.checkoutIntent(ctx, tx, intentID, subjectID)
		return err
	})
	return result, err
}

func (s *PostgresStore) checkoutIntent(ctx context.Context, tx *PostgresTransaction, intentID, subjectID string) (*CheckoutIntent, error) {
	typedIntentID, err := postgresUUID(intentID, "checkout intent ID")
	if err != nil {
		return nil, err
	}
	typedSubjectID, err := postgresUUID(subjectID, "checkout subject ID")
	if err != nil {
		return nil, err
	}
	rows, err := tx.Query(ctx, "SELECT (result.intent).* FROM bursar.get_checkout_intent($1::uuid, $2::uuid) AS result", typedIntentID, typedSubjectID)
	if err != nil {
		return nil, err
	}
	return checkoutIntentFromRows(rows)
}

// checkoutIntentFromRows keeps projection validation independent from the
// transport. PostgreSQL remains the integration boundary, while malformed or
// incomplete rows can be verified deterministically without mocking pgx.
func checkoutIntentFromRows(rows []map[string]any) (*CheckoutIntent, error) {
	if len(rows) == 0 {
		return nil, nil
	}
	row, err := rowRequired(rows, "get_checkout_intent")
	if err != nil {
		return nil, err
	}
	id, err := requiredRowText(row, "id", "get_checkout_intent")
	if err != nil {
		return nil, err
	}
	userID, err := requiredRowText(row, "subject_id", "get_checkout_intent")
	if err != nil {
		return nil, err
	}
	provider, err := requiredRowText(row, "provider", "get_checkout_intent")
	if err != nil {
		return nil, err
	}
	kind, err := requiredRowText(row, "checkout_kind", "get_checkout_intent")
	if err != nil {
		return nil, err
	}
	productKey, err := requiredRowText(row, "product_key", "get_checkout_intent")
	if err != nil {
		return nil, err
	}
	status, err := requiredRowText(row, "status", "get_checkout_intent")
	if err != nil {
		return nil, err
	}
	expiresAt, err := rowTime(row, "expires_at", "get_checkout_intent")
	if err != nil {
		return nil, err
	}
	createdAt, err := rowTime(row, "created_at", "get_checkout_intent")
	if err != nil {
		return nil, err
	}
	updatedAt, err := rowTime(row, "updated_at", "get_checkout_intent")
	if err != nil {
		return nil, err
	}
	requestDigest, err := checkoutRowDigest(row)
	if err != nil {
		return nil, err
	}
	return &CheckoutIntent{
		ID:                 id,
		SubjectID:          userID,
		OfferKey:           productKey,
		Provider:           provider,
		CheckoutKind:       kind,
		ProductKey:         productKey,
		ProviderSessionID:  optionalRowText(row, "provider_session_id"),
		ProviderURL:        optionalRowText(row, "checkout_url"),
		Status:             status,
		IdempotencyKey:     optionalRowText(row, "operation_key"),
		RequestDigest:      requestDigest,
		ProviderCustomerID: optionalRowText(row, "provider_customer_id"),
		ExpiresAt:          expiresAt,
		CreatedAt:          createdAt,
		UpdatedAt:          updatedAt,
	}, nil
}

func checkoutRequestDigest(input CheckoutIntentCreate) ([32]byte, error) {
	// This exact camelCase compact map is shared with the Python and
	// JavaScript SDKs. Subject ownership and idempotency are enforced by SQL's
	// subject-scoped operation-key constraint; including them here would make
	// cross-SDK replays falsely conflict.
	kind := input.CheckoutKind
	if kind == "credit_topup" {
		kind = "topup"
	}
	keys := make([]string, 0, len(input.Metadata))
	for key := range input.Metadata {
		keys = append(keys, key)
	}
	sort.Slice(keys, func(i, j int) bool {
		a, b := utf16.Encode([]rune(keys[i])), utf16.Encode([]rune(keys[j]))
		for n := 0; n < len(a) && n < len(b); n++ {
			if a[n] != b[n] {
				return a[n] < b[n]
			}
		}
		return len(a) < len(b)
	})
	metadata := make([][2]string, 0, len(keys))
	for _, key := range keys {
		metadata = append(metadata, [2]string{key, input.Metadata[key]})
	}
	payload := map[string]any{
		"accountId":    input.AccountID,
		"cancelUrl":    input.CancelURL,
		"checkoutKind": kind,
		"email":        input.Email,
		"metadata":     metadata,
		"offerKey":     input.ProductKey,
		"provider":     input.Provider,
		"quantity":     input.Quantity,
		"returnUrl":    input.ReturnURL,
	}
	if input.Region != "" {
		payload["region"] = input.Region
	}
	var buffer bytes.Buffer
	encoder := json.NewEncoder(&buffer)
	encoder.SetEscapeHTML(false)
	err := encoder.Encode(payload)
	if err != nil {
		return [32]byte{}, NewError("serialize checkout request", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest, Cause: err})
	}
	encoded := bytes.TrimSuffix(buffer.Bytes(), []byte("\n"))
	// encoding/json escapes U+2028 and U+2029; JSON.stringify writes them
	// literally. Preserve escaped backslashes while converting those escapes.
	var canonical bytes.Buffer
	for i := 0; i < len(encoded); i++ {
		if encoded[i] == '\\' && i+1 < len(encoded) {
			if encoded[i+1] == '\\' {
				canonical.Write(encoded[i : i+2])
				i++
				continue
			}
			if i+6 <= len(encoded) && (string(encoded[i:i+6]) == `\u2028` || string(encoded[i:i+6]) == `\u2029`) {
				if encoded[i+5] == '8' {
					canonical.WriteRune('\u2028')
				} else {
					canonical.WriteRune('\u2029')
				}
				i += 5
				continue
			}
		}
		canonical.WriteByte(encoded[i])
	}
	return sha256.Sum256(canonical.Bytes()), nil
}

func textFromScalar(value any, operation string) (string, error) {
	if text, ok := textValue(value); ok && strings.TrimSpace(text) != "" {
		return strings.TrimSpace(text), nil
	}
	return "", NewStoreError(operation+" returned an invalid identifier", ErrorOptions{})
}

func checkoutRowDigest(row map[string]any) (string, error) {
	value, exists := row["request_digest"]
	if !exists || value == nil {
		return "", NewStoreError("get_checkout_intent returned no request digest", ErrorOptions{})
	}
	switch raw := value.(type) {
	case []byte:
		if len(raw) != sha256.Size {
			return "", NewStoreError("get_checkout_intent returned an invalid request digest", ErrorOptions{})
		}
		return hex.EncodeToString(raw), nil
	case string:
		decoded, err := hex.DecodeString(raw)
		if err != nil || len(decoded) != sha256.Size {
			return "", NewStoreError("get_checkout_intent returned an invalid request digest", ErrorOptions{Cause: err})
		}
		return strings.ToLower(raw), nil
	default:
		return "", NewStoreError("get_checkout_intent returned an invalid request digest", ErrorOptions{})
	}
}

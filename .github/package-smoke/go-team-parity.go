package main

import (
	"context"
	"errors"
	"fmt"
	bursar "github.com/Zonastery/bursar/golang/v3"
	"github.com/shopspring/decimal"
	"os"
)

func main() {
	ctx := context.Background()
	store, err := bursar.NewPostgresStore(ctx, os.Getenv("DATABASE_URL"), bursar.PostgresStoreOptions{
		TenantID:            os.Getenv("BURSAR_TENANT_ID"),
		ProviderEnvironment: bursar.ProviderEnvironmentTest,
	})
	if err != nil {
		panic(err)
	}
	defer store.Close()
	sdk, err := bursar.New(bursar.Options{CreditStore: store})
	if err != nil {
		panic(err)
	}
	if err = sdk.Catalog.Load(ctx); err != nil {
		panic(err)
	}
	phase := os.Getenv("PARITY_PHASE")
	tokens, fraction, key := "0", "1.23000", "parity:free"
	if phase == "paid" {
		tokens, key = "1", "parity:paid"
	}
	if phase == "conflict" {
		fraction = "1.24"
	}
	if phase == "denied" {
		key = "parity:denied"
	}
	if phase == "jsfree" {
		key = "parity:js-free"
	}
	operation, member := "completion", os.Getenv("MEMBER_ID")
	if phase == "conflict_operation" {
		operation = "completion_alternate"
	}
	if phase == "conflict_member" {
		member = os.Getenv("OTHER_MEMBER_ID")
	}
	metrics := bursar.UsageMetrics{
		Operation: operation,
		Measures: map[string]decimal.Decimal{
			"tokens":   decimal.RequireFromString(tokens),
			"large":    decimal.RequireFromString("9007199254740993.0"),
			"fraction": decimal.RequireFromString(fraction),
		},
		Dimensions: map[string]any{"enabled": true},
	}
	result, err := sdk.Credits.DeductTeamUsage(ctx, os.Getenv("TEAM_ID"), member, metrics, bursar.PricedTeamDeductionOptions{IdempotencyKey: key, Metadata: bursar.CreditMetadata{
		"traceId":           "0123456789abcdef0123456789abcdef",
		"spanId":            "0123456789abcdef",
		"providerRequestId": "request",
		"referenceType":     "job",
		"referenceId":       "42",
		"nullable":          nil,
		"nested":            map[string]any{"value": nil},
		"breakdown_total":   "spoof",
		"idempotencyKey":    "spoof",
	}})
	if phase == "conflict" || phase == "conflict_member" || phase == "conflict_operation" || phase == "denied" {
		var actual *bursar.BursarError
		if !errors.As(err, &actual) {
			panic(fmt.Sprintf("expected typed error: %v", err))
		}
		expected := bursar.ErrorCodeIdempotencyConflict
		if phase == "denied" {
			expected = bursar.ErrorCodeOperationNotAllowed
		}
		if actual.Code != expected {
			panic(fmt.Sprintf("error code %s, want %s", actual.Code, expected))
		}
		return
	}
	if err != nil {
		panic(err)
	}
	amount, balance := "0", "5"
	if phase == "paid" {
		amount, balance = "1", "4"
	}
	if result.Idempotent != (os.Getenv("EXPECT_REPLAY") == "1") || !result.Amount.Equal(bursar.MustAmount(amount)) || result.TeamBalanceAfter == nil || !result.TeamBalanceAfter.Equal(bursar.MustAmount(balance)) {
		panic(fmt.Sprintf("unexpected result: %+v", result))
	}
}

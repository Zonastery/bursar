package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"time"

	bursar "github.com/Zonastery/bursar/golang/v3"
	"github.com/shopspring/decimal"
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
	phase, user := os.Getenv("PARITY_PHASE"), os.Getenv("PERSONAL_USER_ID")
	fraction := "1.23000"
	if phase == "conflict" {
		fraction = "1.24"
	}
	metrics := bursar.UsageMetrics{
		Operation: "completion",
		Measures: map[string]decimal.Decimal{
			"tokens":   decimal.RequireFromString("1.0"),
			"large":    decimal.RequireFromString("9007199254740993"),
			"fraction": decimal.RequireFromString(fraction),
		},
		Dimensions: map[string]any{"enabled": true},
	}
	metadata := bursar.CreditMetadata{
		"traceId":           "0123456789abcdef0123456789abcdef",
		"spanId":            "0123456789abcdef",
		"providerRequestId": "request",
		"referenceType":     "job",
		"referenceId":       "42",
		"nullable":          nil,
		"nested":            map[string]any{"value": nil},
		"breakdown_total":   "spoof",
		"idempotencyKey":    "spoof",
	}
	replay := os.Getenv("EXPECT_REPLAY") == "1"
	switch phase {
	case "fund", "fund_conflict":
		expiry := time.Date(2099, time.January, 1, 0, 0, 0, 0, time.UTC)
		if phase == "fund_conflict" {
			expiry = expiry.Add(24 * time.Hour)
		}
		grant, err := sdk.Credits.AddCredits(ctx, user, bursar.MustAmount("10"), bursar.AddCreditsOptions{
			Type: "purchase", IdempotencyKey: "personal:fund", ExpiresAt: &expiry,
			Metadata: bursar.CreditMetadata{"referenceType": "order", "referenceId": "42"},
		})
		if phase == "fund_conflict" {
			requireCode(err, bursar.ErrorCodeIdempotencyConflict)
			return
		}
		if err != nil || grant.Idempotent != replay {
			panic(fmt.Sprintf("fund = %+v, %v", grant, err))
		}
	case "overdraw":
		_, err := sdk.Credits.DeductCredits(ctx, user, bursar.MustAmount("11"), bursar.AddCreditsOptions{IdempotencyKey: "personal:overdraw"})
		requireCode(err, bursar.ErrorCodeInsufficientCredits)
	case "reserve":
		result, err := sdk.Credits.ReserveUsage(ctx, user, metrics, bursar.ReserveOptions{IdempotencyKey: "personal:reserve", Metadata: metadata})
		if err != nil || result.LeaseID == "" || (os.Getenv("LEASE_ID") != "" && result.LeaseID != os.Getenv("LEASE_ID")) {
			panic(fmt.Sprintf("reserve: %+v %v", result, err))
		}
	case "settle":
		result, err := sdk.Credits.SettleUsage(ctx, user, os.Getenv("LEASE_ID"), metrics, bursar.SettleOptions{IdempotencyKey: "personal:settle", Metadata: metadata})
		if err != nil || result.Idempotent != replay {
			panic(fmt.Sprintf("settle: %+v %v", result, err))
		}
	case "record":
		result, err := sdk.Credits.RecordUsageMetrics(ctx, user, metrics, bursar.PricedUsageRecordOptions{IdempotencyKey: "personal:record", Metadata: metadata})
		if err != nil || result.Idempotent != replay {
			panic(fmt.Sprintf("record: %+v %v", result, err))
		}
	default:
		result, err := sdk.Credits.DeductUsage(ctx, user, metrics, bursar.PricedUsageOptions{IdempotencyKey: "personal:debit", Metadata: metadata})
		if phase == "conflict" {
			requireCode(err, bursar.ErrorCodeIdempotencyConflict)
			return
		}
		if err != nil || result.Idempotent != replay || !result.Amount.Equal(bursar.MustAmount("1")) {
			panic(fmt.Sprintf("deduct: %+v %v", result, err))
		}
	}
}

func requireCode(err error, code bursar.ErrorCode) {
	var actual *bursar.BursarError
	if !errors.As(err, &actual) || actual.Code != code {
		panic(fmt.Sprintf("expected %s, got %v", code, err))
	}
}

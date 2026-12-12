package bursar

import (
	"context"
	"math/big"
	"testing"

	"github.com/jackc/pgx/v5/pgconn"
	"github.com/shopspring/decimal"
)

type quoteRaceStore struct {
	*pricedCreditsStoreStub
	planCalls   int
	attempts    []DeductWithAllowanceOptions
	amounts     []Amount
	nextPlan    *GetUserPlanResult
	nextCatalog *CatalogRevision
}

func (s *quoteRaceStore) GetUserPlan(context.Context, string) (GetUserPlanResult, error) {
	s.planCalls++
	return s.plan, nil
}
func (s *quoteRaceStore) DeductWithAllowance(_ context.Context, user string, amount Amount, options DeductWithAllowanceOptions) (DeductionResult, error) {
	s.attempts = append(s.attempts, options)
	s.amounts = append(s.amounts, amount)
	if len(s.attempts) == 1 && s.nextCatalog != nil {
		s.active = s.nextCatalog
		if s.nextPlan != nil {
			s.plan = *s.nextPlan
		}
		return DeductionResult{}, NewStoreError("stale", ErrorOptions{Cause: &pgconn.PgError{Code: "PZ003"}})
	}
	balance := MustAmount("10000000000000000")
	return DeductionResult{UserID: user, Amount: amount, BalanceAfter: &balance}, nil
}

func flatJobCatalog(rate string) map[string]any {
	config := pricedCreditsCatalog("pro", rate)
	pricing := config["pricing"].(map[string]any)
	op := pricing["operations"].(map[string]any)["completion"].(map[string]any)
	op["measures"] = map[string]any{"jobs": map[string]any{"unit": "job"}}
	rule := pricing["rate_cards"].(map[string]any)["pro"].(map[string]any)["operations"].(map[string]any)["completion"].(map[string]any)["unmatched"].(map[string]any)["charge"].(map[string]any)
	rule["measure"] = "jobs"
	rule["unit_size"] = "1"
	return config
}
func TestFlatJobQuotesSinglePlanAndRetriesPlanChanges(t *testing.T) {
	for _, planless := range []bool{false, true} {
		t.Run(map[bool]string{false: "assigned", true: "planless"}[planless], func(t *testing.T) {
			first := &CatalogRevision{ID: "one", Version: 1, Config: flatJobCatalog("0.000001")}
			second := &CatalogRevision{ID: "two", Version: 2, Config: flatJobCatalog("2.000001")}
			plan := GetUserPlanResult{PlanID: "old", RateCard: "pro"}
			next := GetUserPlanResult{PlanID: "new", RateCard: "pro"}
			if planless {
				plan.PlanID = ""
				next.PlanID = ""
			}
			store := &quoteRaceStore{pricedCreditsStoreStub: &pricedCreditsStoreStub{active: first, plan: plan}, nextPlan: &next, nextCatalog: second}
			svc, err := NewCreditsService(store, CreditsServiceOptions{})
			if err != nil {
				t.Fatal(err)
			}
			if err = svc.Catalog().Load(context.Background()); err != nil {
				t.Fatal(err)
			}
			result, err := svc.DeductFlatJob(context.Background(), "user", "completion", PricedUsageOptions{IdempotencyKey: "flat"})
			if err != nil {
				t.Fatal(err)
			}
			if store.planCalls != 2 || len(store.attempts) != 2 {
				t.Fatalf("plan reads=%d calls=%d", store.planCalls, len(store.attempts))
			}
			for i, expected := range []struct {
				plan    string
				version int
				amount  string
			}{{plan.PlanID, 1, "0.000001"}, {next.PlanID, 2, "2.000001"}} {
				got := store.attempts[i].ExpectedPricing
				if got == nil || got.PlanID != expected.plan || got.CatalogVersion != expected.version || !store.amounts[i].Equal(MustAmount(expected.amount)) || !store.attempts[i].Measures["jobs"].Equal(MustAmount("1")) {
					t.Fatalf("attempt %d: expected=%+v amount=%s options=%+v", i, got, store.amounts[i], store.attempts[i])
				}
			}
			if !result.Amount.Equal(MustAmount("2.000001")) {
				t.Fatalf("final amount=%s", result.Amount)
			}
		})
	}
}
func TestExactLargeAndMicrocreditQuotes(t *testing.T) {
	revision := &CatalogRevision{ID: "large", Version: 1, Config: pricedCreditsCatalog("pro", "0.001")}
	store := &pricedCreditsStoreStub{active: revision, plan: GetUserPlanResult{PlanID: "p", RateCard: "pro"}}
	svc, err := NewCreditsService(store, CreditsServiceOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if err = svc.Catalog().Load(context.Background()); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct{ tokens, amount string }{{"1", "0.000001"}, {"9007199254740993", "9007199254.740993"}} {
		result, err := svc.DeductUsage(context.Background(), "user", pricedCreditsMetrics(tc.tokens), PricedUsageOptions{IdempotencyKey: tc.tokens})
		if err != nil {
			t.Fatal(err)
		}
		if !result.Amount.Equal(MustAmount(tc.amount)) || store.deductOptions.ExpectedPricing.CatalogVersion != 1 {
			t.Fatalf("result=%+v quote=%+v", result, store.deductOptions.ExpectedPricing)
		}
	}
}
func TestLeasePricingRejectsDifferentOperation(t *testing.T) {
	old := &CatalogRevision{ID: "old", Version: 1, Config: pricedCreditsCatalog("pro", "0.001")}
	store := &pricedCreditsStoreStub{revisions: map[int]*CatalogRevision{1: old}, leasePricing: &LeasePricingContext{CatalogVersion: 1, RateCard: "pro", OperationType: "other"}}
	svc, err := NewCatalogService(store)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = svc.CalculateForLease(context.Background(), "user", "lease", pricedCreditsMetrics("1")); err == nil {
		t.Fatal("different lease operation accepted")
	}
	store.leasePricing.OperationType = "completion"
	quote, err := svc.CalculateForLease(context.Background(), "user", "lease", pricedCreditsMetrics("1"))
	if err != nil || !quote.Total.Equal(MustAmount("0.000001")) {
		t.Fatalf("old lease quote=%+v error=%v", quote, err)
	}
}
func TestDecimalSizeGuardIgnoresInsignificantZeros(t *testing.T) {
	coefficient := new(big.Int).Exp(big.NewInt(10), big.NewInt(17000), nil)
	value := decimal.NewFromBigInt(coefficient, -17000)
	if got, err := boundedDecimalString(value); err != nil || got != "1" {
		t.Fatalf("got %q error=%v", got, err)
	}
	huge := decimal.New(1, 17000)
	if _, err := boundedDecimalString(huge); err == nil {
		t.Fatal("oversized expansion accepted")
	}
}
func TestDirectTeamRejectsTinyNegativeBeforeStore(t *testing.T) {
	store := &pricedCreditsStoreStub{}
	svc, err := NewCreditsService(store, CreditsServiceOptions{})
	if err != nil {
		t.Fatal(err)
	}
	_, err = svc.DeductTeam(context.Background(), "team", "user", MustAmount("-0.0000001"), TeamDeductionOptions{Operation: "test", IdempotencyKey: "negative"})
	if err == nil || store.teamOptions.IdempotencyKey != "" {
		t.Fatalf("error=%v store options=%+v", err, store.teamOptions)
	}
}

func TestPostgresAmountsRejectLossyFloatAndPreserveHistoricalJSON(t *testing.T) {
	for _, raw := range []any{float64(9007199254740993), float64(0.000001), float32(1)} {
		if _, err := parseAmount(raw, "amount"); err == nil {
			t.Fatalf("accepted lossy monetary type %T", raw)
		}
	}
	values, err := amountMap([]byte(`{"large":9007199254740993.000001,"micro":1e-6}`), "amounts")
	if err != nil || !values["large"].Equal(MustAmount("9007199254740993.000001")) || !values["micro"].Equal(MustAmount("0.000001")) {
		t.Fatalf("amounts=%v error=%v", values, err)
	}
	if _, err := amountMap(map[string]any{"amount": float64(1.1)}, "amounts"); err == nil {
		t.Fatal("already-decoded float accepted")
	}
}

func TestAdmissionUsesOneEffectivePlanPerRequest(t *testing.T) {
	ctx := context.Background()
	store := &quoteRaceStore{pricedCreditsStoreStub: &pricedCreditsStoreStub{
		active: &CatalogRevision{ID: "one", Version: 1, Config: pricedCreditsCatalog("pro", "1")},
		plan: GetUserPlanResult{
			PlanID: "pro", RateCard: "pro",
			CreditPolicy: &PlanCreditPolicy{Type: "credit_line", CreditLimit: new(MustAmount("5"))},
			Admission:    &PlanAdmissionPolicy{MaxInFlight: new(4), Operations: map[string]PlanAdmissionOperation{"completion": {MaxInFlight: new(2)}}},
		},
	}}
	svc, err := NewCreditsService(store, CreditsServiceOptions{MaxConcurrent: new(7)})
	if err != nil {
		t.Fatal(err)
	}
	metrics := pricedCreditsMetrics("1000")
	_, err = svc.ReserveUsage(ctx, "user", metrics, ReserveOptions{IdempotencyKey: "priced"})
	if err != nil || store.planCalls != 1 || store.reserveOpts.MaxConcurrent == nil || *store.reserveOpts.MaxConcurrent != 2 || !store.reserveOpts.Floor.Equal(MustAmount("-5")) || store.reserveOpts.BillingMode != BillingModeOverdraft {
		t.Fatalf("priced reserve: reads=%d options=%+v err=%v", store.planCalls, store.reserveOpts, err)
	}
	_, err = svc.Reserve(ctx, "user", MustAmount("1"), ReserveOptions{IdempotencyKey: "raw"})
	if err != nil || store.planCalls != 2 || store.reserveOpts.MaxConcurrent == nil || *store.reserveOpts.MaxConcurrent != 4 || !store.reserveOpts.Floor.Equal(MustAmount("-5")) {
		t.Fatalf("raw reserve: reads=%d options=%+v err=%v", store.planCalls, store.reserveOpts, err)
	}
	priced, err := svc.CanAffordUsage(ctx, "user", metrics, CanAffordOptions{})
	if err != nil || store.planCalls != 3 || !priced.Affordable || !priced.Spendable.Equal(MustAmount("5")) {
		t.Fatalf("priced affordability: reads=%d result=%+v err=%v", store.planCalls, priced, err)
	}
	raw, err := svc.CanAfford(ctx, "user", MustAmount("6"), CanAffordOptions{})
	if err != nil || store.planCalls != 4 || raw.Affordable || !raw.Spendable.Equal(MustAmount("5")) {
		t.Fatalf("raw affordability: reads=%d result=%+v err=%v", store.planCalls, raw, err)
	}
	store.plan = GetUserPlanResult{PlanID: "strict"}
	_, err = svc.Reserve(ctx, "user", MustAmount("1"), ReserveOptions{IdempotencyKey: "strict"})
	if err != nil || store.reserveOpts.MaxConcurrent != nil || !store.reserveOpts.Floor.IsZero() || store.reserveOpts.BillingMode != BillingModeStrict {
		t.Fatalf("strict plan: options=%+v err=%v", store.reserveOpts, err)
	}
}

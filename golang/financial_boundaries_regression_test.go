package bursar

import (
	"context"
	"encoding/json"
	"errors"
	"testing"

	"github.com/jackc/pgx/v5/pgconn"
	"github.com/shopspring/decimal"
)

func TestDecimalFinancialContextBoundaryErrors(t *testing.T) {
	invalid := decimal.New(1, 1000000)
	one := MustAmount("1")
	if _, err := roundDecimalContext(invalid); err == nil {
		t.Fatal("round accepted invalid exponent")
	}
	for _, tc := range []struct {
		name string
		f    func() error
	}{
		{"right addend", func() error { _, err := decimalArithmetic(one, invalid, '+'); return err }},
		{"product exponent", func() error {
			_, err := decimalArithmetic(decimal.New(1, 600000), decimal.New(1, 600000), '*')
			return err
		}},
		{"right divisor", func() error { _, err := decimalDiv(one, invalid); return err }},
		{"left dividend", func() error { _, err := decimalTruncDiv(invalid, one); return err }},
		{"right integer divisor", func() error { _, err := decimalTruncDiv(one, invalid); return err }},
		{"invalid operation", func() error { _, err := decimalArithmetic(one, one, '?'); return err }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if err := tc.f(); err == nil {
				t.Fatal("invalid numeric operation accepted")
			}
		})
	}
	zero, err := decimalDiv(DecimalZero, one)
	if err != nil || !zero.IsZero() {
		t.Fatalf("zero quotient=%v err=%v", zero, err)
	}
	result, err := decimalTruncDiv(MustAmount("-7"), MustAmount("2"))
	if err != nil || !result.Equal(MustAmount("-3")) {
		t.Fatalf("truncated=%s err=%v", result, err)
	}
}

func TestExpressionFinancialFailures(t *testing.T) {
	invalid := decimal.New(1, 1000000)
	for _, tc := range []struct {
		expression string
		vars       map[string]Amount
	}{
		{"x + (1 / 0)", map[string]Amount{"x": MustAmount("1")}},
		{"round(x)", map[string]Amount{"x": invalid}},
		{"round(1, x)", map[string]Amount{"x": invalid}},
		{"round(1, x)", map[string]Amount{"x": MustAmount("1000000")}},
		{"percentile(50, x, x)", map[string]Amount{"x": invalid}},
	} {
		if _, err := EvaluateExpression(tc.expression, tc.vars); err == nil {
			t.Errorf("%s accepted invalid arithmetic", tc.expression)
		}
	}
}

func TestTeamReceiptProjectionRejectsMalformedOrInconsistentRows(t *testing.T) {
	tests := []struct {
		name string
		row  map[string]any
	}{
		{"missing amount", map[string]any{"replayed": false}},
		{"invalid balance", map[string]any{"amount": "1", "balance_after": "bad", "replayed": false}},
		{"missing replay flag", map[string]any{"amount": "1", "balance_after": "5"}},
		{"mismatched committed amount", map[string]any{"amount": "2", "balance_after": "5", "replayed": false}},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if _, err := teamDeductionResultFromRow(MustAmount("1"), tc.row); err == nil {
				t.Fatal("invalid receipt accepted")
			}
		})
	}
	result, err := teamDeductionResultFromRow(MustAmount("1"), map[string]any{"amount": "0", "replayed": false, "error_code": "not_team_member"})
	if err != nil || !result.Amount.IsZero() || result.ErrorCode != "not_team_member" {
		t.Fatalf("denied result=%+v err=%v", result, err)
	}
	if _, err := parseAmount(json.Number("1einvalid"), "amount"); err == nil {
		t.Fatal("malformed JSON amount accepted")
	}
}

func TestQuoteRefreshFailureAndPricingFailures(t *testing.T) {
	store := &pricedCreditsStoreStub{}
	catalog, err := NewCatalogService(store)
	if err != nil {
		t.Fatal(err)
	}
	attempts := 0
	_, err = withFreshQuote(context.Background(), catalog, func() (int, error) {
		attempts++
		return 0, NewStoreError("stale", ErrorOptions{Cause: &pgconn.PgError{Code: "PZ003"}})
	})
	if err == nil || attempts != 1 {
		t.Fatalf("refresh error=%v attempts=%d", err, attempts)
	}
	failure := errors.New("unexpected write failure")
	attempts = 0
	_, err = withFreshQuote(context.Background(), catalog, func() (int, error) { attempts++; return 0, failure })
	if !errors.Is(err, failure) || attempts != 1 {
		t.Fatalf("write error=%v attempts=%d", err, attempts)
	}
	svc, err := NewCreditsService(store, CreditsServiceOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if _, err = svc.DeductFlatJob(context.Background(), "user", "completion", PricedUsageOptions{}); err == nil {
		t.Fatal("missing idempotency key accepted")
	}
	if _, err = svc.DeductFlatJob(context.Background(), "user", "missing", PricedUsageOptions{IdempotencyKey: "key"}); err == nil {
		t.Fatal("missing catalog accepted")
	}
}

func TestStoredJSONFinancialBoundaries(t *testing.T) {
	decoded, err := jsonValue(`{"amount":9007199254740993.000001}`, "receipt")
	if err != nil {
		t.Fatal(err)
	}
	amount, err := parseAmount(decoded.(map[string]any)["amount"], "receipt.amount")
	if err != nil || !amount.Equal(MustAmount("9007199254740993.000001")) {
		t.Fatalf("amount=%s err=%v", amount, err)
	}
	passthrough := json.Number("0.000001")
	if got, err := jsonValue(passthrough, "receipt"); err != nil || got != passthrough {
		t.Fatalf("passthrough=%v err=%v", got, err)
	}
	if _, err := jsonValue(`{"amount":`, "receipt"); err == nil {
		t.Fatal("malformed receipt accepted")
	}
	if got, err := amountMap(nil, "breakdown"); err != nil || got != nil {
		t.Fatalf("missing optional breakdown=%v err=%v", got, err)
	}
	if _, err := amountMap(`{"amount":`, "breakdown"); err == nil {
		t.Fatal("malformed breakdown accepted")
	}
	if _, _, _, err := operationPayload(OperationUsageOptions{Dimensions: map[string]any{"bad": make(chan int)}}, nil); err == nil {
		t.Fatal("unserializable dimensions accepted")
	}
}

func TestExpectedPricingSQLArguments(t *testing.T) {
	if expectedPlanID(nil) != nil || expectedCatalogVersion(nil) != nil {
		t.Fatal("absent quote should not constrain SQL")
	}
	planless := &ExpectedPricing{CatalogVersion: 7}
	if expectedPlanID(planless) != nil || expectedCatalogVersion(planless) != 7 {
		t.Fatalf("planless guard plan=%v revision=%v", expectedPlanID(planless), expectedCatalogVersion(planless))
	}
	assigned := &ExpectedPricing{PlanID: "plan-1", CatalogVersion: 8}
	if expectedPlanID(assigned) != "plan-1" || expectedCatalogVersion(assigned) != 8 {
		t.Fatalf("assigned guard plan=%v revision=%v", expectedPlanID(assigned), expectedCatalogVersion(assigned))
	}
}

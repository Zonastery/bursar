package bursar

import (
	"testing"

	"github.com/google/uuid"
)

func TestPostgresAccountSignupIsExplicitAndReplaySafe(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	sdk, _ := newFinancialSDK(t, ctx, config, &financialProvider{name: "alpha"})
	baseline := financialCatalogConfig(t)
	defer func() {
		if _, err := sdk.Catalog.PublishAndActivate(ctx, baseline, "signup-restore", newAssignmentsRollout(baseline)); err != nil {
			t.Errorf("restore catalog: %v", err)
		}
	}()
	catalog := financialCatalogConfig(t)
	catalog["credits"].(map[string]any)["grant_programs"] = map[string]any{
		"welcome": map[string]any{"trigger": "account_created", "awards": []any{map[string]any{"amount": "5", "bucket": "general"}}},
	}
	if _, err := sdk.Catalog.PublishAndActivate(ctx, catalog, "signup-test", newAssignmentsRollout(catalog)); err != nil {
		t.Fatal(err)
	}
	userID := uuid.NewString()
	if _, err := sdk.Credits.AddCredits(ctx, userID, MustAmount("1"), AddCreditsOptions{Type: "purchase", Bucket: "general", IdempotencyKey: "ordinary-credit"}); err != nil {
		t.Fatal(err)
	}
	before, err := sdk.Credits.GetBalance(ctx, userID)
	if err != nil || !before.Balance.Equal(MustAmount("1")) {
		t.Fatalf("ordinary credit balance=%+v err=%v", before, err)
	}
	input := AccountCreatedInput{AccountID: userID, EventKey: "signup", Region: "US"}
	first, err := sdk.Accounts.OnAccountCreated(ctx, input)
	if err != nil || !first.PlanAssigned || len(first.Grants) != 1 || !first.Grants[0].Amount.Equal(MustAmount("5")) {
		t.Fatalf("signup=%+v err=%v", first, err)
	}
	replay, err := sdk.Accounts.OnAccountCreated(ctx, input)
	if err != nil || replay.PlanAssigned || len(replay.Grants) != 1 || !replay.Grants[0].Idempotent {
		t.Fatalf("replay=%+v err=%v", replay, err)
	}
	after, err := sdk.Credits.GetBalance(ctx, userID)
	if err != nil || !after.Balance.Equal(MustAmount("6")) {
		t.Fatalf("signup balance=%+v err=%v", after, err)
	}
}

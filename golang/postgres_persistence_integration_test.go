// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package bursar

import (
	"testing"
	"time"

	"github.com/google/uuid"
)

func TestPostgresPlanChangeReceiptRecovery(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	sdk, store := newFinancialSDK(t, ctx, config, &financialProvider{name: "alpha"})
	runID, accountID := uuid.NewString(), uuid.NewString()
	now := time.Now().UTC().Truncate(time.Second)
	periodEnd := now.Add(30 * 24 * time.Hour)
	catalog := financialCatalogConfig(t)
	offers := catalog["commerce"].(map[string]any)["offers"].(map[string]any)
	offers["pro_year"] = map[string]any{"type": "subscription", "display_name": "Pro yearly", "plan": "pro", "billing_interval": map[string]any{"unit": "year", "count": 1}, "price": map[string]any{"amount_minor": 9000, "currency": "USD"}, "providers": map[string]any{"alpha": map[string]any{"type": "stripe_price", "price_id": "alpha-pro-year"}}}
	if _, err := sdk.Catalog.PublishAndActivate(ctx, catalog, "go-receipt-test", newAssignmentsRollout(catalog)); err != nil {
		t.Fatal(err)
	}
	if err := sdk.Billing.UpsertCustomer(ctx, "alpha", "cus-"+runID, accountID, "billing@example.com"); err != nil {
		t.Fatal(err)
	}
	offer, err := sdk.Billing.ResolveOffer(ctx, "alpha", "", "alpha-pro-month")
	if err != nil || offer == nil {
		t.Fatalf("source offer = %+v, error = %v", offer, err)
	}
	target, err := sdk.Billing.ResolveOffer(ctx, "alpha", "", "alpha-pro-year")
	if err != nil || target == nil {
		t.Fatalf("target offer = %+v, error = %v", target, err)
	}
	subscriptionID := "sub-" + runID
	if _, err = store.UpsertBillingSubscriptionState(ctx, CommerceSubscription{Provider: "alpha", ProviderSubscriptionID: subscriptionID, AccountID: accountID, ProviderCustomerID: "cus-" + runID, OfferID: offer.ID, Status: "active", CurrentPeriodStart: &now, CurrentPeriodEnd: &periodEnd, ProviderUpdatedAt: now}); err != nil {
		t.Fatal(err)
	}
	region := "US"
	input := BillingSubscriptionChangeCreate{Provider: "alpha", ProviderSubscriptionID: subscriptionID, ToOfferID: target.ID, ToOfferKey: target.OfferKey, ToPlanKey: target.PlanKey, ToInterval: target.Interval, Effective: "renewal", EffectiveAt: periodEnd, ProrationBehavior: "none", OperationKey: "receipt-" + runID, QuoteFingerprint: "fingerprint", Region: &region}
	change, err := store.CreateBillingSubscriptionChange(ctx, input)
	if err != nil || !change.Created || change.ErrorMessage != "provider_outcome_unknown" {
		t.Fatalf("create = %+v, error = %v", change, err)
	}
	confirmInput := ConfirmPlanChangeInput{AccountID: accountID, OfferKey: target.OfferKey, Region: &region, OperationKey: input.OperationKey, QuoteFingerprint: input.QuoteFingerprint}
	pending, err := sdk.Commerce.ConfirmPlanChange(ctx, confirmInput)
	if err != nil || !pending.Pending || !pending.ProviderOutcomeUnknown || pending.Scheduled {
		t.Fatalf("public pending replay = %+v, error = %v", pending, err)
	}
	replay, err := store.CreateBillingSubscriptionChange(ctx, input)
	if err != nil || replay.Created || replay.ID != change.ID {
		t.Fatalf("replay = %+v, error = %v", replay, err)
	}
	applied := "applied"
	if err := store.UpdateBillingSubscriptionChange(ctx, change.ID, BillingSubscriptionChangeUpdate{State: &applied}); err != nil {
		t.Fatal(err)
	}
	terminal, err := store.FindBillingSubscriptionChange(ctx, "alpha", subscriptionID, input.OperationKey)
	if err != nil || terminal == nil || terminal.State != applied || terminal.QuoteFingerprint != input.QuoteFingerprint || terminal.Region != region {
		t.Fatalf("terminal = %+v, error = %v", terminal, err)
	}
	confirmed, err := sdk.Commerce.ConfirmPlanChange(ctx, confirmInput)
	if err != nil || !confirmed.Success || !confirmed.Unchanged || confirmed.Pending {
		t.Fatalf("public applied replay = %+v, error = %v", confirmed, err)
	}
}

func TestPostgresBillingPersistenceSurface(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	provider := &financialProvider{name: "alpha"}
	sdk, store := newFinancialSDK(t, ctx, config, provider)
	accountID := uuid.NewString()
	runID := uuid.NewString()
	now := time.Now().UTC().Truncate(time.Second)
	periodEnd := now.Add(30 * 24 * time.Hour)

	if err := sdk.Billing.UpsertCustomer(ctx, "alpha", "cus-"+runID, accountID, "billing@example.com"); err != nil {
		t.Fatalf("upsert customer: %v", err)
	}
	customer, err := sdk.Billing.GetCustomerByUserID(ctx, accountID, "alpha")
	if err != nil || customer == nil || customer.ProviderCustomerID != "cus-"+runID {
		t.Fatalf("customer = %+v, error = %v", customer, err)
	}
	byProvider, err := store.GetBillingCustomerByProvider(ctx, "alpha", "cus-"+runID)
	if err != nil || byProvider == nil || byProvider.AccountID != accountID {
		t.Fatalf("provider customer = %+v, error = %v", byProvider, err)
	}
	catalog := financialCatalogConfig(t)
	commerce := catalog["commerce"].(map[string]any)
	offers := commerce["offers"].(map[string]any)
	offers["pro_year"] = map[string]any{
		"type": "subscription", "display_name": "Pro yearly", "plan": "pro",
		"billing_interval": map[string]any{"unit": "year", "count": 1},
		"price":            map[string]any{"amount_minor": 9000, "currency": "USD"},
		"providers":        map[string]any{"alpha": map[string]any{"type": "stripe_price", "price_id": "alpha-pro-year"}},
	}
	if _, err := sdk.Catalog.PublishAndActivate(ctx, catalog, "go-persistence-billing", newAssignmentsRollout(catalog)); err != nil {
		if typed, ok := AsBursarError(err); ok && typed.Unwrap() != nil {
			t.Fatalf("publish isolated change catalog: %v: %v", err, typed.Unwrap())
		}
		t.Fatalf("publish isolated change catalog: %v", err)
	}
	offer, err := sdk.Billing.ResolveOffer(ctx, "alpha", "", "alpha-pro-month")
	if err != nil || offer == nil || offer.ID == "" {
		t.Fatalf("resolved offer = %+v, error = %v", offer, err)
	}

	subscriptionID := "sub-" + runID
	internalSubscriptionID, err := store.UpsertBillingSubscriptionState(ctx, CommerceSubscription{
		Provider: "alpha", ProviderSubscriptionID: subscriptionID, AccountID: accountID,
		ProviderCustomerID: "cus-" + runID, OfferID: offer.ID, Status: "active",
		CurrentPeriodStart: &now, CurrentPeriodEnd: &periodEnd, ProviderUpdatedAt: now,
	})
	if err != nil || internalSubscriptionID == "" {
		t.Fatalf("upsert subscription = %q, error = %v", internalSubscriptionID, err)
	}
	bySubscription, err := store.GetBillingSubscriptionByProvider(ctx, "alpha", subscriptionID)
	if err != nil || bySubscription == nil || bySubscription.AccountID != accountID {
		t.Fatalf("provider subscription = %+v, error = %v", bySubscription, err)
	}
	resolvedAccountID, err := store.ResolveBillingEventAccount(ctx, BillingEvent{
		Provider: "alpha", Subscription: &BillingSubscription{ProviderSubscriptionID: subscriptionID},
	})
	if err != nil || resolvedAccountID != accountID {
		t.Fatalf("subscription webhook account = %q, error = %v; want %q", resolvedAccountID, err, accountID)
	}
	allSubscriptions, err := sdk.Billing.GetUserSubscription(ctx, accountID)
	if err != nil || allSubscriptions == nil || allSubscriptions.ProviderSubscriptionID != subscriptionID {
		if typed, ok := AsBursarError(err); ok && typed.Unwrap() != nil {
			t.Fatalf("user subscription: %v: %v", err, typed.Unwrap())
		}
		t.Fatalf("user subscription = %+v, error = %v", allSubscriptions, err)
	}
	targetOffer, err := sdk.Billing.ResolveOffer(ctx, "alpha", "", "alpha-pro-year")
	if err != nil || targetOffer == nil || targetOffer.ID == offer.ID {
		t.Fatalf("target offer = %+v, error = %v", targetOffer, err)
	}
	region := "US"
	changeInput := BillingSubscriptionChangeCreate{Provider: "alpha", ProviderSubscriptionID: subscriptionID, ToOfferID: targetOffer.ID, ToOfferKey: targetOffer.OfferKey, ToPlanKey: targetOffer.PlanKey, ToInterval: targetOffer.Interval, Effective: "renewal", EffectiveAt: periodEnd, ProrationBehavior: "none", OperationKey: "persist-change-" + runID, QuoteFingerprint: "quote-fingerprint", Region: &region}
	change, err := sdk.Billing.CreateBillingSubscriptionChange(ctx, changeInput)
	if err != nil || change.ID == "" || change.State != "scheduled" || !change.Created || change.ErrorMessage != "provider_outcome_unknown" {
		t.Fatalf("create subscription change = %+v, error = %v", change, err)
	}
	replayedChange, err := sdk.Billing.CreateBillingSubscriptionChange(ctx, changeInput)
	if err != nil || replayedChange.ID != change.ID || replayedChange.Created {
		t.Fatalf("subscription change replay = %+v, error = %v", replayedChange, err)
	}
	openChange, err := sdk.Billing.GetOpenBillingSubscriptionChange(ctx, "alpha", subscriptionID)
	if err != nil || openChange == nil || openChange.ID != change.ID {
		t.Fatalf("open subscription change = %+v, error = %v", openChange, err)
	}
	if _, err := store.UpsertBillingSubscriptionState(ctx, CommerceSubscription{
		Provider: "alpha", ProviderSubscriptionID: subscriptionID, AccountID: uuid.NewString(),
		ProviderCustomerID: "cus-" + runID, OfferID: targetOffer.ID, Status: "active",
		CurrentPeriodStart: &now, CurrentPeriodEnd: &periodEnd, ProviderUpdatedAt: now.Add(time.Second),
	}); err == nil {
		t.Fatal("subscription plan change committed despite a rejected subscription upsert")
	}
	rolledBackChange, err := sdk.Billing.GetOpenBillingSubscriptionChange(ctx, "alpha", subscriptionID)
	if err != nil || rolledBackChange == nil || rolledBackChange.ID != change.ID || rolledBackChange.State != "scheduled" {
		t.Fatalf("plan change after rolled-back upsert = %+v, error = %v", rolledBackChange, err)
	}
	rolledBackSubscription, err := store.GetBillingSubscriptionByProvider(ctx, "alpha", subscriptionID)
	if err != nil || rolledBackSubscription == nil || rolledBackSubscription.OfferID != offer.ID {
		t.Fatalf("subscription after rolled-back plan change = %+v, error = %v", rolledBackSubscription, err)
	}
	applied := "applied"
	providerOperationID := "provider-op-" + runID
	if err := sdk.Billing.UpdateBillingSubscriptionChange(ctx, change.ID, BillingSubscriptionChangeUpdate{State: &applied, ProviderOperationID: &providerOperationID}); err != nil {
		t.Fatalf("apply subscription change: %v", err)
	}
	if openChange, err := sdk.Billing.GetOpenBillingSubscriptionChange(ctx, "alpha", subscriptionID); err != nil || openChange != nil {
		t.Fatalf("open change after apply = %+v, error = %v", openChange, err)
	}
	terminalChange, err := store.FindBillingSubscriptionChange(ctx, "alpha", subscriptionID, changeInput.OperationKey)
	if err != nil || terminalChange == nil || terminalChange.State != "applied" || terminalChange.QuoteFingerprint != changeInput.QuoteFingerprint || terminalChange.Region != region {
		t.Fatalf("terminal change = %+v, error = %v", terminalChange, err)
	}

	preferences := BillingPreferences{AccountID: accountID, AutoRecharge: true, OverageProtection: true, EmailNotifications: true, UsageAlerts: true, InvoiceReminders: false}
	if err := sdk.Billing.UpdateUserPreferences(ctx, preferences); err != nil {
		t.Fatalf("update preferences: %v", err)
	}
	gotPreferences, err := sdk.Billing.GetUserPreferences(ctx, accountID)
	if err != nil || gotPreferences == nil || !gotPreferences.AutoRecharge || gotPreferences.InvoiceReminders {
		t.Fatalf("preferences = %+v, error = %v", gotPreferences, err)
	}

	invoiceID := "inv-" + runID
	if err := store.UpsertBillingInvoiceState(ctx, BillingInvoiceUpsert{Provider: "alpha", ProviderInvoiceID: invoiceID, ProviderSubscriptionID: subscriptionID, AccountID: accountID, Status: "paid", AmountPaidMinor: 1000, AmountDueMinor: 1000, Currency: "USD", PeriodStart: &now, PeriodEnd: &periodEnd, ProviderUpdatedAt: now}); err != nil {
		t.Fatalf("upsert invoice: %v", err)
	}
	invoices, err := sdk.Billing.ListBillingInvoices(ctx, accountID, ListBillingInvoicesOptions{})
	if err != nil || len(invoices.Items) != 1 || invoices.Items[0].ProviderInvoiceID != invoiceID {
		t.Fatalf("invoices = %+v, error = %v", invoices, err)
	}

	paymentID := "pay-" + runID
	internalPaymentID, err := store.UpsertBillingPaymentState(ctx, BillingPaymentUpsert{Provider: "alpha", ProviderPaymentID: paymentID, AccountID: accountID, AmountMinor: 500, Currency: "USD", Purpose: "credit_topup", Status: "succeeded", ProviderUpdatedAt: now})
	if err != nil || internalPaymentID == "" {
		t.Fatalf("upsert payment = %q, error = %v", internalPaymentID, err)
	}
	payment, err := store.GetBillingPaymentByProvider(ctx, "alpha", paymentID)
	if err != nil || payment == nil || payment.AmountMinor != 500 {
		t.Fatalf("payment = %+v, error = %v", payment, err)
	}
	refund := BillingRefundUpsert{Provider: "alpha", ProviderRefundID: "refund-" + runID, ProviderPaymentID: paymentID, AccountID: accountID, AmountMinor: 100, Currency: "USD", Reason: "requested_by_customer", Status: "pending", ProviderUpdatedAt: now}
	if action, err := store.UpsertBillingRefundState(ctx, refund); err != nil || action != "refund_recorded" {
		t.Fatalf("upsert refund = %q, error = %v", action, err)
	}
	refund.Status = "succeeded"
	refund.ProviderUpdatedAt = now.Add(time.Second)
	if _, err := store.UpsertBillingRefundState(ctx, refund); err == nil {
		t.Fatal("settled top-up refund without a credit grant was accepted")
	}
	if _, err := store.UpsertBillingRefundState(ctx, BillingRefundUpsert{Provider: "alpha", ProviderRefundID: "refund-missing-" + runID, ProviderPaymentID: "missing-" + runID, AccountID: accountID, AmountMinor: 100, Currency: "USD", Reason: "requested_by_customer", Status: "succeeded", ProviderUpdatedAt: now}); err == nil {
		t.Fatal("refund for unknown payment was accepted")
	}

	claimEvent := BillingEvent{EventID: "evt-claim-" + runID, Provider: "alpha", Type: BillingEventCustomerCreated, OccurredAt: now, AccountID: accountID, Customer: &BillingCustomer{ProviderCustomerID: "cus-" + runID}}
	claim, err := store.ClaimBillingEvent(ctx, claimEvent)
	if err != nil || claim.State != BillingEventClaimed || claim.ClaimToken == "" {
		t.Fatalf("claim = %+v, error = %v", claim, err)
	}
	resolvedAccount, err := store.ResolveBillingEventAccount(ctx, claimEvent)
	if err != nil || resolvedAccount != accountID {
		t.Fatalf("resolved event account = %q, error = %v", resolvedAccount, err)
	}
	completed, err := store.CompleteBillingEvent(ctx, "alpha", claimEvent.EventID, claim.ClaimToken)
	if err != nil || !completed {
		t.Fatalf("complete claim = %v, error = %v", completed, err)
	}
	duplicateClaim, err := store.ClaimBillingEvent(ctx, claimEvent)
	if err != nil || duplicateClaim.State != BillingEventDuplicate {
		t.Fatalf("duplicate claim = %+v, error = %v", duplicateClaim, err)
	}

	retryEvent := claimEvent
	retryEvent.EventID = "evt-retry-" + runID
	retryClaim, err := store.ClaimBillingEvent(ctx, retryEvent)
	if err != nil || retryClaim.State != BillingEventClaimed {
		t.Fatalf("retry claim = %+v, error = %v", retryClaim, err)
	}
	failed, err := store.FailBillingEvent(ctx, "alpha", retryEvent.EventID, retryClaim.ClaimToken, "provider timeout")
	if err != nil || !failed {
		t.Fatalf("fail claim = %v, error = %v", failed, err)
	}
	retryAgain, err := store.ClaimBillingEvent(ctx, retryEvent)
	if err != nil || retryAgain.State != BillingEventClaimed {
		t.Fatalf("reclaimed event = %+v, error = %v", retryAgain, err)
	}
	completed, err = store.CompleteBillingEvent(ctx, "alpha", retryEvent.EventID, retryAgain.ClaimToken)
	if err != nil || !completed {
		t.Fatalf("complete retry = %v, error = %v", completed, err)
	}
}

// TestPostgresCreditPersistenceSurface keeps the high-value read/write
// projections together: each assertion is against the committed PostgreSQL
// result, rather than an in-memory service projection.
func TestPostgresCreditPersistenceSurface(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	store := openPostgresIntegrationStore(t, ctx, config, config.tenantID)
	defer store.Close()
	sdk, err := New(Options{CreditStore: store, BillingStore: store})
	if err != nil {
		t.Fatalf("construct facade: %v", err)
	}
	defer sdk.Close()

	userID := uuid.NewString()
	grant, err := sdk.Credits.AddCredits(ctx, userID, MustAmount("20.125000"), AddCreditsOptions{
		Type: "purchase", Bucket: "purchased", IdempotencyKey: "persist-grant-" + userID,
	})
	if err != nil {
		t.Fatalf("grant credits: %v", err)
	}
	if grant.EntryID == "" || !grant.NewBalance.Equal(MustAmount("20.125000")) {
		t.Fatalf("grant = %+v", grant)
	}

	usage, err := sdk.Credits.RecordUsage(ctx, userID, "completion", MustAmount("1.250000"), RecordUsageOptions{
		OperationUsageOptions: OperationUsageOptions{Model: "model-a", Region: "us-east"},
		IdempotencyKey:        "persist-usage-" + userID,
	})
	if err != nil {
		t.Fatalf("record usage: %v", err)
	}
	if usage.UsageID == "" {
		t.Fatal("record usage returned no usage ID")
	}
	charged, err := sdk.Credits.Deduct(ctx, userID, MustAmount("2.125000"), DeductWithAllowanceOptions{
		Operation: "completion", OperationUsageOptions: OperationUsageOptions{Model: "model-a", Region: "us-east"},
		IdempotencyKey: "persist-deduct-" + userID,
	})
	if err != nil {
		t.Fatalf("deduct credits: %v", err)
	}
	if charged.EntryID == "" || charged.UsageChargeID == "" {
		t.Fatalf("deduction = %+v", charged)
	}
	receipt, err := sdk.Credits.GetOperationReceipt(ctx, userID, "persist-deduct-"+userID, OperationReceiptCharge)
	if err != nil || receipt == nil || receipt.UsageChargeID != charged.UsageChargeID || receipt.Charged == nil || !receipt.Charged.Equal(charged.Amount) {
		t.Fatalf("charge receipt = %+v, error = %v", receipt, err)
	}
	missingReceipt, err := sdk.Credits.GetOperationReceipt(ctx, userID, "unknown", OperationReceiptCharge)
	if err != nil || missingReceipt != nil {
		t.Fatalf("missing receipt = %+v, error = %v", missingReceipt, err)
	}
	otherReceipt, err := sdk.Credits.GetOperationReceipt(ctx, uuid.NewString(), "persist-deduct-"+userID, OperationReceiptCharge)
	if err != nil || otherReceipt != nil {
		t.Fatalf("other subject receipt = %+v, error = %v", otherReceipt, err)
	}

	ledger, err := sdk.Credits.ListLedgerEntries(ctx, userID, ListLedgerEntriesOptions{Limit: 10})
	if err != nil || len(ledger.Items) < 2 {
		t.Fatalf("ledger = %+v, error = %v", ledger, err)
	}
	entry, err := sdk.Credits.GetLedgerEntry(ctx, userID, charged.EntryID)
	if err != nil || entry == nil || entry.EntryID != charged.EntryID {
		t.Fatalf("ledger entry = %+v, error = %v", entry, err)
	}
	usagePage, err := sdk.Credits.ListUsageCharges(ctx, userID, ListUsageChargesOptions{Limit: 10})
	if err != nil || len(usagePage.Items) == 0 {
		t.Fatalf("usage charges = %+v, error = %v", usagePage, err)
	}

	lease, err := sdk.Credits.Reserve(ctx, userID, MustAmount("3"), ReserveOptions{OperationType: "completion", IdempotencyKey: "persist-lease-" + userID, TTL: time.Minute})
	if err != nil || lease.LeaseID == "" {
		t.Fatalf("reserve = %+v, error = %v", lease, err)
	}
	leaseReceipt, err := sdk.Credits.GetOperationReceipt(ctx, userID, "persist-lease-"+userID, OperationReceiptLease)
	if err != nil || leaseReceipt == nil || leaseReceipt.ReceiptID != lease.LeaseID || leaseReceipt.Status != "active" {
		t.Fatalf("lease receipt = %+v, error = %v", leaseReceipt, err)
	}
	if _, err := sdk.Credits.Renew(ctx, userID, lease.LeaseID, 2*time.Minute); err != nil {
		t.Fatalf("renew lease: %v", err)
	}
	released, err := sdk.Credits.Release(ctx, userID, lease.LeaseID)
	if err != nil || released.LeaseID != lease.LeaseID {
		t.Fatalf("release = %+v, error = %v", released, err)
	}
	releasedAgain, err := sdk.Credits.Release(ctx, userID, lease.LeaseID)
	if err != nil || releasedAgain.LeaseID != lease.LeaseID {
		t.Fatalf("release replay = %+v, error = %v", releasedAgain, err)
	}

	start := time.Now().UTC().Add(-time.Hour)
	end := time.Now().UTC().Add(time.Hour)
	if rows, err := sdk.Credits.SpendByUser(ctx, start, end); err != nil || len(rows) == 0 {
		t.Fatalf("spend by user = %+v, error = %v", rows, err)
	}
	if rows, err := sdk.Credits.SpendByModel(ctx, start, end); err != nil || len(rows) == 0 {
		t.Fatalf("spend by model = %+v, error = %v", rows, err)
	}
	if rows, err := sdk.Credits.TopUsers(ctx, 10, start, end); err != nil || len(rows) == 0 {
		t.Fatalf("top users = %+v, error = %v", rows, err)
	}
	if rows, err := sdk.Credits.DailySpend(ctx, start, end); err != nil || len(rows) == 0 {
		t.Fatalf("daily spend = %+v, error = %v", rows, err)
	}
	stats, err := sdk.Credits.AggregateStats(ctx, start, end)
	if err != nil || stats.TotalCreditsConsumed.LessThan(MustAmount("2.125000")) {
		t.Fatalf("aggregate stats = %+v, error = %v", stats, err)
	}

	team, err := sdk.Credits.CreateTeam(ctx, uuid.NewString(), "persist-team", CreateTeamOptions{IdempotencyKey: "persist-team-" + userID, InitialBalance: MustAmount("5")})
	if err != nil || team.TeamID == "" {
		t.Fatalf("create team = %+v, error = %v", team, err)
	}
	member, err := sdk.Credits.AddTeamMember(ctx, team.TeamID, userID, AddTeamMemberOptions{Role: TeamRoleMember})
	if err != nil || member.UserID != userID {
		t.Fatalf("add team member = %+v, error = %v", member, err)
	}
	teamDebit, err := sdk.Credits.DeductTeam(ctx, team.TeamID, userID, MustAmount("1"), TeamDeductionOptions{Operation: "team_completion", IdempotencyKey: "persist-team-debit-" + userID})
	if err != nil || teamDebit.EntryID == "" {
		t.Fatalf("team debit = %+v, error = %v", teamDebit, err)
	}
	teamReplay, err := sdk.Credits.DeductTeam(ctx, team.TeamID, userID, MustAmount("1"), TeamDeductionOptions{Operation: "team_completion", IdempotencyKey: "persist-team-debit-" + userID})
	if err != nil || !teamReplay.Idempotent || teamReplay.EntryID != teamDebit.EntryID {
		t.Fatalf("team replay = %+v, error = %v", teamReplay, err)
	}
	if members, err := sdk.Credits.GetTeamMembers(ctx, team.TeamID); err != nil || len(members) < 2 {
		t.Fatalf("team members = %+v, error = %v", members, err)
	}
	if balance, err := sdk.Credits.GetTeamBalance(ctx, team.TeamID); err != nil || balance == nil || !balance.Balance.Equal(MustAmount("4")) {
		t.Fatalf("team balance = %+v, error = %v", balance, err)
	}

	active, err := sdk.Catalog.GetActive(ctx)
	if err != nil || active == nil || active.Version < 1 {
		t.Fatalf("active catalog = %+v, error = %v", active, err)
	}
	history, err := sdk.Catalog.GetHistory(ctx)
	if err != nil || len(history) == 0 {
		t.Fatalf("catalog history = %+v, error = %v", history, err)
	}
	revision, err := sdk.Catalog.GetRevision(ctx, active.Version)
	if err != nil || revision == nil || revision.Version != active.Version {
		t.Fatalf("catalog revision = %+v, error = %v", revision, err)
	}
}

func TestPostgresUsageChargeReversal(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	store := openPostgresIntegrationStore(t, ctx, config, config.tenantID)
	defer store.Close()
	sdk, err := New(Options{CreditStore: store, BillingStore: store})
	if err != nil {
		t.Fatal(err)
	}
	defer sdk.Close()
	userID := uuid.NewString()
	if _, err := sdk.Credits.AddCredits(ctx, userID, MustAmount("5"), AddCreditsOptions{Type: "purchase", Bucket: "purchased", IdempotencyKey: integrationKey("reverse-fund")}); err != nil {
		t.Fatal(err)
	}
	chargeKey := integrationKey("reverse-charge")
	charge, err := sdk.Credits.Deduct(ctx, userID, MustAmount("1"), DeductWithAllowanceOptions{Operation: "completion", IdempotencyKey: chargeKey})
	if err != nil {
		t.Fatal(err)
	}
	receipt, err := sdk.Credits.GetOperationReceipt(ctx, userID, chargeKey, OperationReceiptCharge)
	if err != nil || receipt == nil || receipt.UsageChargeID != charge.UsageChargeID {
		t.Fatalf("receipt = %+v, %v", receipt, err)
	}
	options := ReverseUsageChargeOptions{IdempotencyKey: integrationKey("reverse"), Reason: "failed job"}
	result, err := sdk.Credits.ReverseUsageCharge(ctx, userID, receipt.UsageChargeID, options)
	if err != nil || result.Replayed || result.ReversalID == "" {
		t.Fatalf("reversal = %+v, %v", result, err)
	}
	replay, err := sdk.Credits.ReverseUsageCharge(ctx, userID, receipt.UsageChargeID, options)
	if err != nil || !replay.Replayed || replay.ReversalID != result.ReversalID {
		t.Fatalf("replay = %+v, %v", replay, err)
	}
	options.IdempotencyKey = integrationKey("conflict")
	if _, err = sdk.Credits.ReverseUsageCharge(ctx, userID, receipt.UsageChargeID, options); err == nil {
		t.Fatal("accepted conflicting reversal")
	}
}

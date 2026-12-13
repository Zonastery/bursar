// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package bursar

import (
	"context"
	"errors"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
)

// financialProvider is deliberately a provider-boundary fake: all financial
// state below is persisted by Postgres and all provider calls remain visible
// for idempotency assertions.
type financialProvider struct {
	name          string
	checkoutCalls []CheckoutSessionRequest
	checkoutState string
	methods       []PaymentMethodInfo
	chargeStatus  SavedPaymentChargeStatus
	chargeCalls   []SavedPaymentChargeParams
	paymentID     string
}

func (p *financialProvider) Name() string { return p.name }

func (p *financialProvider) CreateCheckoutSession(_ context.Context, request CheckoutSessionRequest) (CheckoutSession, error) {
	p.checkoutCalls = append(p.checkoutCalls, request)
	return CheckoutSession{
		ID:         "session-" + request.IdempotencyKey,
		URL:        "https://checkout.example/" + request.IdempotencyKey,
		CustomerID: "cus-" + request.AccountID,
	}, nil
}

func (p *financialProvider) HandleWebhook(context.Context, WebhookRequest) (WebhookResult, error) {
	return WebhookResult{}, errors.New("financial integration test does not use provider webhook normalization")
}

func (p *financialProvider) GetCheckoutSessionStatus(context.Context, string) (string, error) {
	if p.checkoutState == "" {
		return "open", nil
	}
	return p.checkoutState, nil
}

func (p *financialProvider) ListPaymentMethods(context.Context, string) ([]PaymentMethodInfo, error) {
	return p.methods, nil
}

func (p *financialProvider) PreviewSavedPaymentCharge(context.Context, SavedPaymentChargeParams) (SavedPaymentChargeQuote, error) {
	return SavedPaymentChargeQuote{AmountMinor: 500, Currency: "USD"}, nil
}

func (p *financialProvider) ChargeSavedPaymentMethod(_ context.Context, params SavedPaymentChargeParams) (SavedPaymentChargeResult, error) {
	p.chargeCalls = append(p.chargeCalls, params)
	status := p.chargeStatus
	if status == "" {
		status = SavedPaymentChargeProcessing
	}
	paymentID := p.paymentID
	if paymentID == "" {
		paymentID = "auto-" + params.IdempotencyKey
	}
	return SavedPaymentChargeResult{ProviderPaymentID: paymentID, Status: status, AmountMinor: int64Pointer(500), Currency: "USD"}, nil
}

func financialCatalogConfig(t *testing.T) map[string]any {
	t.Helper()
	config := checkoutTestConfig(t)
	commerce := config["commerce"].(map[string]any)
	commerce["providers"].(map[string]any)["alpha"] = map[string]any{"type": "stripe"}
	offers := commerce["offers"].(map[string]any)
	proMonth := offers["pro_month"].(map[string]any)
	proMonth["cycle_grant"] = map[string]any{
		"amount":  "12.345678",
		"bucket":  "general",
		"renewal": "replace_previous",
	}
	proMonth["providers"] = map[string]any{
		"alpha": map[string]any{
			"type":     "stripe_price",
			"price_id": "alpha-pro-month",
		},
	}
	offers = map[string]any{"pro_month": proMonth}
	commerce["offers"] = offers
	offers["credit_pack"] = map[string]any{
		"type":             "topup",
		"display_name":     "Precise credit pack",
		"credits_per_unit": "1234.567891",
		"bucket":           "general",
		"lot_behavior":     "separate_lots",
		"quantity":         map[string]any{"minimum": 1, "maximum": 10, "default": 1},
		"price":            map[string]any{"amount_minor": 500, "currency": "USD"},
		"providers": map[string]any{
			"alpha": map[string]any{
				"type":     "stripe_price",
				"price_id": "alpha-credit-pack",
			},
		},
	}
	commerce["auto_recharge"] = map[string]any{
		"eligible_topups": []string{"credit_pack"},
		"balance_below":   map[string]any{"minimum": "100", "maximum": "5000", "default": "1000"},
		"rearm_above":     "6000",
		"quantity":        map[string]any{"minimum": 1, "maximum": 3, "default": 1},
		"limits": map[string]any{
			"max_purchases":    3,
			"window":           map[string]any{"type": "rolling", "duration": map[string]any{"unit": "day", "count": 30}},
			"max_charge_minor": 500,
			"cooldown":         map[string]any{"unit": "hour", "count": 1},
		},
	}
	return config
}

func newFinancialSDK(t *testing.T, ctx context.Context, config postgresIntegrationConfig, provider *financialProvider) (*Bursar, *PostgresStore) {
	t.Helper()
	store := openPostgresIntegrationStore(t, ctx, config, config.tenantID)
	t.Cleanup(func() { _ = store.Close() })
	registry, err := NewProviderRegistry(
		ProviderFactoryContext{TenantID: config.tenantID, ProviderEnvironment: config.providerEnvironment},
		map[string]ProviderFactory{
			provider.name: func(context.Context, ProviderFactoryContext) (PaymentProvider, error) {
				return provider, nil
			},
		},
	)
	if err != nil {
		t.Fatalf("construct provider registry: %v", err)
	}
	sdk, err := New(Options{
		CreditStore:  store,
		BillingStore: store,
		CommerceOptions: &CommerceOptions{
			Providers:       registry,
			DefaultProvider: provider.name,
		},
	})
	if err != nil {
		t.Fatalf("construct financial facade: %v", err)
	}
	t.Cleanup(func() { _ = sdk.Close() })
	previous, err := sdk.Catalog.GetActive(ctx)
	if err != nil || previous == nil {
		t.Fatalf("read previous active catalog: %+v, error = %v", previous, err)
	}
	t.Cleanup(func() {
		restoreCtx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		defer cancel()
		if _, restoreErr := sdk.Catalog.PublishAndActivate(restoreCtx, previous.Config, "go-financial-integration-restore", newAssignmentsRollout(previous.Config)); restoreErr != nil {
			t.Errorf("restore active catalog: %v", restoreErr)
		}
	})
	catalog := financialCatalogConfig(t)
	if _, err := sdk.Catalog.PublishAndActivate(ctx, catalog, "go-financial-integration", newAssignmentsRollout(catalog)); err != nil {
		if typed, ok := AsBursarError(err); ok && typed.Unwrap() != nil {
			t.Fatalf("publish financial catalog: %v: %v", err, typed.Unwrap())
		}
		t.Fatalf("publish financial catalog: %v", err)
	}
	return sdk, store
}

func newAssignmentsRollout(catalog map[string]any) CatalogRollout {
	rollout := CatalogRollout{Plans: make(map[string]PlanRollout)}
	if plans, ok := catalog["plans"].(map[string]any); ok {
		for planKey := range plans {
			rollout.Plans[planKey] = PlanRollout{Effective: "new_assignments_only"}
		}
	}
	return rollout
}

func financialContext(t *testing.T) (context.Context, context.CancelFunc, postgresIntegrationConfig) {
	t.Helper()
	config := requirePostgresIntegration(t)
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	return ctx, cancel, config
}

func TestPostgresSubscriptionCycleGrantIsExactAndReplaySafe(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	sdk, _ := newFinancialSDK(t, ctx, config, &financialProvider{name: "alpha"})
	runID := uuid.NewString()
	accountID := uuid.NewString()
	now := time.Now().UTC().Truncate(time.Second)
	periodEnd := now.Add(30 * 24 * time.Hour)
	subscription := &BillingSubscription{
		ProviderSubscriptionID: "sub-cycle-" + runID,
		Status:                 "active",
		Interval:               "month",
		IntervalCount:          1,
		PeriodStart:            &now,
		PeriodEnd:              &periodEnd,
		Refs:                   &ProviderRef{PriceID: "alpha-pro-month"},
	}

	created := BillingEvent{
		EventID: "evt-cycle-created-" + runID, Provider: "alpha", Type: BillingEventSubscriptionCreated,
		OccurredAt: now, AccountID: accountID, Subscription: subscription,
	}
	if result, err := sdk.IngestBillingEvent(ctx, created); err != nil || result.Action != "subscription_created" {
		t.Fatalf("create subscription = %+v, error = %v", result, err)
	}

	renew := func(eventID string, occurredAt time.Time) BillingEvent {
		copy := *subscription
		copy.PeriodStart = timePointer(occurredAt)
		end := occurredAt.Add(30 * 24 * time.Hour)
		copy.PeriodEnd = &end
		return BillingEvent{
			EventID: eventID, Provider: "alpha", Type: BillingEventSubscriptionRenewed,
			OccurredAt: occurredAt, AccountID: accountID, Subscription: &copy,
		}
	}
	firstRenewal := renew("evt-cycle-renewed-1-"+runID, now.Add(time.Hour))
	if result, err := sdk.IngestBillingEvent(ctx, firstRenewal); err != nil || result.Action != "subscription_renewed" {
		t.Fatalf("first renewal = %+v, error = %v", result, err)
	}
	assertBalance := func(want string) {
		t.Helper()
		balance, err := sdk.Credits.GetBalance(ctx, accountID)
		if err != nil || !balance.Balance.Equal(MustAmount(want)) {
			t.Fatalf("cycle balance = %s, error = %v; want %s", balance.Balance, err, want)
		}
	}
	assertBalance("12.345678")

	if replay, err := sdk.IngestBillingEvent(ctx, firstRenewal); err != nil || !replay.Duplicate {
		t.Fatalf("renewal replay = %+v, error = %v", replay, err)
	}
	assertBalance("12.345678")

	secondRenewal := renew("evt-cycle-renewed-2-"+runID, now.Add(31*24*time.Hour))
	if result, err := sdk.IngestBillingEvent(ctx, secondRenewal); err != nil || result.Action != "subscription_renewed" {
		t.Fatalf("second renewal = %+v, error = %v", result, err)
	}
	assertBalance("12.345678")
}

func TestPostgresNonCycleFinancialDocumentsPreserveSubscription(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	sdk, store := newFinancialSDK(t, ctx, config, &financialProvider{name: "alpha"})
	runID, accountID := uuid.NewString(), uuid.NewString()
	now := time.Now().UTC().Truncate(time.Second)
	end := now.Add(30 * 24 * time.Hour)
	subscription := &BillingSubscription{ProviderSubscriptionID: "sub-noncycle-" + runID, Status: "active", Interval: "month", IntervalCount: 1, PeriodStart: &now, PeriodEnd: &end, Refs: &ProviderRef{PriceID: "alpha-pro-month"}}
	if _, err := sdk.IngestBillingEvent(ctx, BillingEvent{EventID: "create-" + runID, Provider: "alpha", Type: BillingEventSubscriptionCreated, OccurredAt: now, AccountID: accountID, Subscription: subscription}); err != nil {
		t.Fatal(err)
	}
	paused := *subscription
	if _, err := sdk.IngestBillingEvent(ctx, BillingEvent{EventID: "pause-" + runID, Provider: "alpha", Type: BillingEventSubscriptionPaused, OccurredAt: now.Add(time.Minute), AccountID: accountID, Subscription: &paused}); err != nil {
		t.Fatal(err)
	}
	before, err := store.GetBillingSubscriptionByProvider(ctx, "alpha", subscription.ProviderSubscriptionID)
	if err != nil || before == nil || before.Status != "paused" {
		t.Fatalf("before = %+v, %v", before, err)
	}
	balanceBefore, err := sdk.Credits.GetBalance(ctx, accountID)
	if err != nil {
		t.Fatal(err)
	}
	planBefore, err := sdk.Credits.GetUserPlan(ctx, accountID)
	if err != nil {
		t.Fatal(err)
	}
	cycle := false
	noncycle := *subscription
	noncycle.CyclePayment = &cycle
	invoiceID, paymentID := "invoice-noncycle-"+runID, "payment-noncycle-"+runID
	invoice := BillingEvent{EventID: "invoice-" + runID, Provider: "alpha", Type: BillingEventInvoicePaid, OccurredAt: now.Add(2 * time.Minute), AccountID: accountID, Subscription: &noncycle, Invoice: &BillingInvoice{ProviderInvoiceID: invoiceID, Status: "paid", Currency: "USD", AmountPaidMinor: 100, AmountDueMinor: 100}}
	if _, err := sdk.IngestBillingEvent(ctx, invoice); err != nil {
		t.Fatalf("invoice: %v", err)
	}
	payment := BillingEvent{EventID: "payment-" + runID, Provider: "alpha", Type: BillingEventPaymentSucceeded, OccurredAt: now.Add(3 * time.Minute), AccountID: accountID, Subscription: &noncycle, Payment: &BillingPayment{ProviderPaymentID: paymentID, InvoiceID: invoiceID, Purpose: "subscription", Status: "succeeded", Currency: "USD", AmountMinor: 100}}
	if _, err := sdk.IngestBillingEvent(ctx, payment); err != nil {
		t.Fatalf("payment: %v", err)
	}
	syntheticID := "synthetic-payment-" + runID
	synthetic := BillingEvent{EventID: "synthetic-" + runID, Provider: "alpha", Type: BillingEventPaymentSucceeded, OccurredAt: now.Add(4 * time.Minute), AccountID: accountID, Subscription: &noncycle, Payment: &BillingPayment{ProviderPaymentID: syntheticID, Purpose: "subscription", Status: "succeeded", Currency: "USD", AmountMinor: 100, TaxMinor: 25}}
	if _, err := sdk.IngestBillingEvent(ctx, synthetic); err != nil {
		t.Fatalf("synthetic payment: %v", err)
	}
	after, err := store.GetBillingSubscriptionByProvider(ctx, "alpha", subscription.ProviderSubscriptionID)
	if err != nil || after == nil || after.Status != before.Status || !after.ProviderUpdatedAt.Equal(before.ProviderUpdatedAt) {
		t.Fatalf("after = %+v, before = %+v, %v", after, before, err)
	}
	planAfter, err := sdk.Credits.GetUserPlan(ctx, accountID)
	if err != nil || planAfter.PlanKey != planBefore.PlanKey {
		t.Fatalf("plan after = %+v, %v", planAfter, err)
	}
	balanceAfter, err := sdk.Credits.GetBalance(ctx, accountID)
	if err != nil || !balanceAfter.Balance.Equal(balanceBefore.Balance) {
		t.Fatalf("balance after = %+v, %v", balanceAfter, err)
	}
	recorded, err := store.GetBillingPaymentByProvider(ctx, "alpha", paymentID)
	if err != nil || recorded == nil || recorded.ProviderInvoiceID != invoiceID {
		t.Fatalf("payment = %+v, %v", recorded, err)
	}
	syntheticPayment, err := store.GetBillingPaymentByProvider(ctx, "alpha", syntheticID)
	if err != nil || syntheticPayment == nil || syntheticPayment.ProviderInvoiceID != syntheticID {
		t.Fatalf("synthetic payment = %+v, %v", syntheticPayment, err)
	}
	invoices, err := sdk.Billing.ListBillingInvoices(ctx, accountID, ListBillingInvoicesOptions{})
	if err != nil || len(invoices.Items) != 2 {
		t.Fatalf("invoices = %+v, %v", invoices, err)
	}
	seen := map[string]bool{}
	for _, invoice := range invoices.Items {
		seen[invoice.ProviderInvoiceID] = true
		if invoice.ProviderInvoiceID == syntheticID && (invoice.AmountPaidMinor != 125 || invoice.AmountDueMinor != 125) {
			t.Fatalf("subscription invoice total excludes tax: %+v", invoice)
		}
	}
	if !seen[invoiceID] || !seen[syntheticID] {
		t.Fatalf("missing linked invoices: %+v", invoices)
	}
}

func TestPostgresPaymentProjectionRollsBackWhenInvoiceFails(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	sdk, store := newFinancialSDK(t, ctx, config, &financialProvider{name: "alpha"})
	callbacks := 0
	if err := sdk.Billing.OnEvent(BillingEventPaymentSucceeded, func(context.Context, BillingEvent, string) { callbacks++ }); err != nil {
		t.Fatal(err)
	}
	name := "test_invoice_fail_" + strings.ReplaceAll(uuid.NewString(), "-", "")
	fn := "bursar." + name
	if _, err := store.client.pool.Exec(ctx, "CREATE FUNCTION "+fn+"() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'injected invoice failure'; END $$"); err != nil {
		t.Fatal(err)
	}
	if _, err := store.client.pool.Exec(ctx, "CREATE TRIGGER "+name+" BEFORE INSERT ON bursar.billing_invoices FOR EACH ROW EXECUTE FUNCTION "+fn+"()"); err != nil {
		t.Fatal(err)
	}
	cleanup := func() {
		_, _ = store.client.pool.Exec(context.Background(), "DROP TRIGGER IF EXISTS "+name+" ON bursar.billing_invoices")
		_, _ = store.client.pool.Exec(context.Background(), "DROP FUNCTION IF EXISTS "+fn+"()")
	}
	defer cleanup()
	accountID := uuid.NewString()
	providerPaymentID := "pay-atomic-" + uuid.NewString()
	providerSubscriptionID := "sub-atomic-" + uuid.NewString()
	now := time.Now().UTC().Truncate(time.Second)
	periodEnd := now.Add(30 * 24 * time.Hour)
	event := BillingEvent{EventID: "evt-atomic-" + uuid.NewString(), Provider: "alpha", Type: BillingEventPaymentSucceeded, OccurredAt: now, AccountID: accountID, Payment: &BillingPayment{ProviderPaymentID: providerPaymentID, AmountMinor: 2000, Currency: "USD", Purpose: "subscription", Status: "succeeded"}, Subscription: &BillingSubscription{ProviderSubscriptionID: providerSubscriptionID, Status: "active", PeriodStart: &now, PeriodEnd: &periodEnd, Refs: &ProviderRef{PriceID: "alpha-pro-month"}}}
	if result, err := sdk.IngestBillingEvent(ctx, event); err == nil && result.Handled {
		t.Fatalf("injected invoice failure handled: %+v", result)
	}
	if callbacks != 0 {
		t.Fatalf("callback fired for rolled-back event: %d", callbacks)
	}
	if payment, err := store.GetBillingPaymentByProvider(ctx, "alpha", providerPaymentID); err != nil || payment != nil {
		t.Fatalf("payment persisted after rollback: %+v, error=%v", payment, err)
	}
	if subscription, err := store.GetBillingSubscriptionByProvider(ctx, "alpha", providerSubscriptionID); err != nil || subscription != nil {
		t.Fatalf("subscription persisted after rollback: %+v, error=%v", subscription, err)
	}
	if balance, err := sdk.Credits.GetBalance(ctx, accountID); err != nil || !balance.Balance.IsZero() {
		t.Fatalf("credits persisted after rollback: %+v, error=%v", balance, err)
	}
	cleanup()
	result, err := sdk.IngestBillingEvent(ctx, event)
	if err != nil || !result.Handled {
		t.Fatalf("retry after rollback: %+v, error=%v", result, err)
	}
	if callbacks != 1 {
		t.Fatalf("callback after successful retry = %d", callbacks)
	}
	if balance, err := sdk.Credits.GetBalance(ctx, accountID); err != nil || !balance.Balance.Equal(MustAmount("12.345678")) {
		t.Fatalf("retry balance = %+v, error=%v", balance, err)
	}
}

func TestPostgresNestedBillingTransactionRejectsOtherStore(t *testing.T) {
	first := &PostgresClient{}
	second := &PostgresStore{client: &PostgresClient{}}
	ctx := context.WithValue(context.Background(), postgresStoreTxKey{}, postgresStoreTxContext{client: first, tx: &PostgresTransaction{}})
	called := false
	err := second.withTx(ctx, func(context.Context, *PostgresTransaction) error { called = true; return nil })
	if err == nil || called {
		t.Fatalf("cross-store transaction: called=%v error=%v", called, err)
	}
	otherTenant := &PostgresStore{client: first, tenantID: "other-tenant"}
	err = otherTenant.withTx(ctx, func(context.Context, *PostgresTransaction) error { called = true; return nil })
	if err == nil || called {
		t.Fatalf("cross-tenant transaction: called=%v error=%v", called, err)
	}
}

func TestPostgresBillingUsesSeparateSameDatabaseCreditStore(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	sdk, billingStore := newFinancialSDK(t, ctx, config, &financialProvider{name: "alpha"})
	creditStore := openPostgresIntegrationStore(t, ctx, config, config.tenantID)
	defer creditStore.Close()
	credits, err := NewCreditsService(creditStore, CreditsServiceOptions{})
	if err != nil {
		t.Fatal(err)
	}
	billing, err := NewBillingService(billingStore, BillingServiceOptions{Provisioning: credits})
	if err != nil {
		t.Fatal(err)
	}
	accountID, runID := uuid.NewString(), uuid.NewString()
	now := time.Now().UTC().Truncate(time.Second)
	end := now.Add(30 * 24 * time.Hour)
	subscription := &BillingSubscription{ProviderSubscriptionID: "sub-separated-" + runID, Status: "active", PeriodStart: &now, PeriodEnd: &end, Refs: &ProviderRef{PriceID: "alpha-pro-month"}}
	if result, err := sdk.IngestBillingEvent(ctx, BillingEvent{EventID: "create-separated-" + runID, Provider: "alpha", Type: BillingEventSubscriptionCreated, OccurredAt: now, AccountID: accountID, Subscription: subscription}); err != nil || !result.Handled {
		t.Fatalf("create = %+v, %v", result, err)
	}
	result, err := billing.Ingest(ctx, BillingEvent{EventID: "change-separated-" + runID, Provider: "alpha", Type: BillingEventSubscriptionPlanChanged, OccurredAt: now.Add(time.Minute), AccountID: accountID, Subscription: subscription})
	if err != nil || !result.Handled {
		t.Fatalf("plan change with separate same-database stores = %+v, %v", result, err)
	}
}

func TestPostgresSettledPaymentOverridesLaterTimestampFailure(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	sdk, store := newFinancialSDK(t, ctx, config, &financialProvider{name: "alpha"})
	accountID, runID := uuid.NewString(), uuid.NewString()
	now := time.Now().UTC().Truncate(time.Second)
	end := now.Add(30 * 24 * time.Hour)
	subscription := &BillingSubscription{ProviderSubscriptionID: "sub-paid-race-" + runID, Status: "active", PeriodStart: &now, PeriodEnd: &end, Refs: &ProviderRef{PriceID: "alpha-pro-month"}}
	if _, err := sdk.IngestBillingEvent(ctx, BillingEvent{EventID: "create-paid-race-" + runID, Provider: "alpha", Type: BillingEventSubscriptionCreated, OccurredAt: now, AccountID: accountID, Subscription: subscription}); err != nil {
		t.Fatal(err)
	}
	invoiceID, paymentID := "invoice-paid-race-"+runID, "payment-paid-race-"+runID
	payment := &BillingPayment{ProviderPaymentID: paymentID, InvoiceID: invoiceID, AmountMinor: 2000, Currency: "USD", Purpose: "subscription", Status: "failed"}
	failed := BillingEvent{EventID: "failed-paid-race-" + runID, Provider: "alpha", Type: BillingEventPaymentFailed, OccurredAt: now.Add(2 * time.Minute), AccountID: accountID, Payment: payment, Subscription: subscription}
	if _, err := sdk.IngestBillingEvent(ctx, failed); err != nil {
		t.Fatal(err)
	}
	paidPayment := *payment
	paidPayment.Status = "succeeded"
	paid := BillingEvent{EventID: "success-paid-race-" + runID, Provider: "alpha", Type: BillingEventPaymentSucceeded, OccurredAt: now.Add(time.Minute), AccountID: accountID, Payment: &paidPayment, Subscription: subscription}
	result, err := sdk.IngestBillingEvent(ctx, paid)
	if err != nil || !result.Handled {
		t.Fatalf("paid event = %+v, error = %v", result, err)
	}
	actual, err := store.GetBillingSubscriptionByProvider(ctx, "alpha", subscription.ProviderSubscriptionID)
	if err != nil || actual == nil || actual.Status != "active" {
		t.Fatalf("settled subscription = %+v, error = %v", actual, err)
	}
	late := failed
	late.EventID = "late-failure-paid-race-" + runID
	late.OccurredAt = now.Add(3 * time.Minute)
	if _, err := sdk.IngestBillingEvent(ctx, late); err != nil {
		t.Fatal(err)
	}
	actual, err = store.GetBillingSubscriptionByProvider(ctx, "alpha", subscription.ProviderSubscriptionID)
	if err != nil || actual == nil || actual.Status != "active" {
		t.Fatalf("subscription after late failure = %+v, error = %v", actual, err)
	}
	invoiceSub := *subscription
	newInvoiceID := "invoice-next-" + runID
	invoiceFailed := BillingEvent{EventID: "invoice-failed-" + runID, Provider: "alpha", Type: BillingEventInvoicePaymentFailed, OccurredAt: now.Add(5 * time.Minute), AccountID: accountID, Invoice: &BillingInvoice{ProviderInvoiceID: newInvoiceID, Status: "open", Currency: "USD", AmountDueMinor: 2000}, Subscription: &invoiceSub}
	if _, err := sdk.IngestBillingEvent(ctx, invoiceFailed); err != nil {
		t.Fatal(err)
	}
	actual, err = store.GetBillingSubscriptionByProvider(ctx, "alpha", subscription.ProviderSubscriptionID)
	if err != nil || actual == nil || actual.Status != "past_due" {
		t.Fatalf("invoice failure subscription = %+v, error = %v", actual, err)
	}
	invoiceSub.Status = "active"
	invoicePaid := BillingEvent{EventID: "invoice-paid-" + runID, Provider: "alpha", Type: BillingEventInvoicePaid, OccurredAt: now.Add(4 * time.Minute), AccountID: accountID, Invoice: &BillingInvoice{ProviderInvoiceID: newInvoiceID, Status: "paid", Currency: "USD", AmountPaidMinor: 2000}, Subscription: &invoiceSub}
	if _, err := sdk.IngestBillingEvent(ctx, invoicePaid); err != nil {
		t.Fatal(err)
	}
	actual, err = store.GetBillingSubscriptionByProvider(ctx, "alpha", subscription.ProviderSubscriptionID)
	if err != nil || actual == nil || actual.Status != "active" {
		t.Fatalf("settled invoice subscription = %+v, error = %v", actual, err)
	}
}

func TestPostgresConcurrentPaidAndFailedPaymentRemainEntitled(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	sdk, store := newFinancialSDK(t, ctx, config, &financialProvider{name: "alpha"})
	for i := 0; i < 3; i++ {
		accountID, runID := uuid.NewString(), uuid.NewString()
		now := time.Now().UTC().Truncate(time.Second)
		end := now.Add(30 * 24 * time.Hour)
		subscription := BillingSubscription{ProviderSubscriptionID: "sub-race-" + runID, Status: "active", PeriodStart: &now, PeriodEnd: &end, Refs: &ProviderRef{PriceID: "alpha-pro-month"}}
		if _, err := sdk.IngestBillingEvent(ctx, BillingEvent{EventID: "create-race-" + runID, Provider: "alpha", Type: BillingEventSubscriptionCreated, OccurredAt: now, AccountID: accountID, Subscription: &subscription}); err != nil {
			t.Fatal(err)
		}
		invoiceID, paymentID := "in-race-"+runID, "pay-race-"+runID
		successSub, failedSub := subscription, subscription
		successPayment := BillingPayment{ProviderPaymentID: paymentID, InvoiceID: invoiceID, AmountMinor: 2000, Currency: "USD", Purpose: "subscription", Status: "succeeded"}
		failedPayment := successPayment
		failedPayment.Status = "failed"
		events := []BillingEvent{
			{EventID: "success-race-" + runID, Provider: "alpha", Type: BillingEventPaymentSucceeded, OccurredAt: now.Add(time.Minute), AccountID: accountID, Payment: &successPayment, Subscription: &successSub},
			{EventID: "failure-race-" + runID, Provider: "alpha", Type: BillingEventPaymentFailed, OccurredAt: now.Add(2 * time.Minute), AccountID: accountID, Payment: &failedPayment, Subscription: &failedSub},
		}
		start := make(chan struct{})
		errorsOut := make(chan error, 2)
		for _, event := range events {
			go func(event BillingEvent) { <-start; _, err := sdk.IngestBillingEvent(ctx, event); errorsOut <- err }(event)
		}
		close(start)
		for range events {
			if err := <-errorsOut; err != nil {
				t.Fatalf("concurrent event: %v", err)
			}
		}
		actual, err := store.GetBillingSubscriptionByProvider(ctx, "alpha", subscription.ProviderSubscriptionID)
		if err != nil || actual == nil || actual.Status != "active" {
			t.Fatalf("concurrent settled subscription = %+v, error = %v", actual, err)
		}
	}
}

func TestPostgresTopupRetryKeepsClaimedCatalogAcrossRevisions(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	sdk, store := newFinancialSDK(t, ctx, config, &financialProvider{name: "alpha"})
	name := "test_payment_fail_" + strings.ReplaceAll(uuid.NewString(), "-", "")
	fn := "bursar." + name
	if _, err := store.client.pool.Exec(ctx, "CREATE FUNCTION "+fn+"() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'injected payment failure'; END $$"); err != nil {
		t.Fatal(err)
	}
	if _, err := store.client.pool.Exec(ctx, "CREATE TRIGGER "+name+" BEFORE INSERT ON bursar.billing_payments FOR EACH ROW EXECUTE FUNCTION "+fn+"()"); err != nil {
		t.Fatal(err)
	}
	cleanup := func() {
		_, _ = store.client.pool.Exec(context.Background(), "DROP TRIGGER IF EXISTS "+name+" ON bursar.billing_payments")
		_, _ = store.client.pool.Exec(context.Background(), "DROP FUNCTION IF EXISTS "+fn+"()")
	}
	defer cleanup()
	accountID, runID := uuid.NewString(), uuid.NewString()
	event := BillingEvent{EventID: "evt-pinned-" + runID, Provider: "alpha", Type: BillingEventPaymentSucceeded, OccurredAt: time.Now().UTC(), AccountID: accountID, Payment: &BillingPayment{ProviderPaymentID: "pay-pinned-" + runID, AmountMinor: 500, Currency: "USD", Purpose: "credit_topup", Status: "succeeded", Refs: &ProviderRef{PriceID: "alpha-credit-pack"}}}
	if result, err := sdk.IngestBillingEvent(ctx, event); err == nil && result.Handled {
		t.Fatalf("injected failure handled: %+v", result)
	}
	cleanup()
	catalog := financialCatalogConfig(t)
	catalog["commerce"].(map[string]any)["offers"].(map[string]any)["credit_pack"].(map[string]any)["credits_per_unit"] = "4321"
	if _, err := sdk.Catalog.PublishAndActivate(ctx, catalog, "changed-topup-test", newAssignmentsRollout(catalog)); err != nil {
		t.Fatal(err)
	}
	if result, err := sdk.IngestBillingEvent(ctx, event); err != nil || !result.Handled {
		t.Fatalf("pinned retry = %+v, error=%v", result, err)
	}
	redelivery := event
	redelivery.EventID = "evt-pinned-redelivery-" + runID
	if result, err := sdk.IngestBillingEvent(ctx, redelivery); err != nil || !result.Handled {
		t.Fatalf("payment redelivery = %+v, error=%v", result, err)
	}
	if balance, err := sdk.Credits.GetBalance(ctx, accountID); err != nil || !balance.Balance.Equal(MustAmount("1234.567891")) {
		t.Fatalf("pinned balance = %+v, error=%v", balance, err)
	}
	ledger, err := sdk.Credits.ListLedgerEntries(ctx, accountID, ListLedgerEntriesOptions{Limit: 10})
	if err != nil || len(ledger.Items) != 1 {
		t.Fatalf("pinned ledger = %+v, error=%v", ledger, err)
	}
}

func TestPostgresInclusiveTopupUsesGrossCustomerAmount(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	sdk, store := newFinancialSDK(t, ctx, config, &financialProvider{name: "alpha"})
	catalog := financialCatalogConfig(t)
	price := catalog["commerce"].(map[string]any)["offers"].(map[string]any)["credit_pack"].(map[string]any)["price"].(map[string]any)
	price["tax_behavior"] = "inclusive"
	if _, err := sdk.Catalog.PublishAndActivate(ctx, catalog, "inclusive-topup-test", newAssignmentsRollout(catalog)); err != nil {
		t.Fatal(err)
	}
	accountID := uuid.NewString()
	event := BillingEvent{EventID: "evt-inclusive-" + uuid.NewString(), Provider: "alpha", Type: BillingEventPaymentSucceeded, OccurredAt: time.Now().UTC(), AccountID: accountID, Payment: &BillingPayment{ProviderPaymentID: "pay-inclusive-" + uuid.NewString(), AmountMinor: 400, TaxMinor: 100, Currency: "USD", Purpose: "credit_topup", Status: "succeeded", Refs: &ProviderRef{PriceID: "alpha-credit-pack"}}}
	result, err := sdk.IngestBillingEvent(ctx, event)
	if err != nil || !result.Handled {
		t.Fatalf("inclusive payment = %+v, error = %v", result, err)
	}
	balance, err := sdk.Credits.GetBalance(ctx, accountID)
	if err != nil || !balance.Balance.Equal(MustAmount("1234.567891")) {
		t.Fatalf("inclusive balance = %+v, error = %v", balance, err)
	}
	wrong := event
	wrong.EventID = "evt-wrong-currency-" + uuid.NewString()
	wrong.Payment = &BillingPayment{ProviderPaymentID: "pay-wrong-currency-" + uuid.NewString(), AmountMinor: 400, TaxMinor: 100, Currency: "EUR", Purpose: "credit_topup", Status: "succeeded", Refs: &ProviderRef{PriceID: "alpha-credit-pack"}}
	wrongResult, wrongErr := sdk.IngestBillingEvent(ctx, wrong)
	if wrongErr == nil && wrongResult.Handled {
		t.Fatalf("wrong currency was handled: %+v", wrongResult)
	}
	if after, err := sdk.Credits.GetBalance(ctx, accountID); err != nil || !after.Balance.Equal(balance.Balance) {
		t.Fatalf("wrong currency changed balance: %+v, error = %v", after, err)
	}
	if persisted, err := store.GetBillingPaymentByProvider(ctx, "alpha", wrong.Payment.ProviderPaymentID); err != nil || persisted != nil {
		t.Fatalf("rejected payment persisted = %+v, error = %v", persisted, err)
	}
}

func TestPostgresCheckoutTopupRefundFinancialInvariants(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	provider := &financialProvider{name: "alpha"}
	sdk, _ := newFinancialSDK(t, ctx, config, provider)
	accountID := uuid.NewString()
	actorID := uuid.NewString()
	runID := uuid.NewString()
	checkoutKey := "go-financial:" + runID + ":checkout"
	paymentID := "go-financial:" + runID + ":payment"
	resolvedTopup, err := sdk.Billing.ResolveTopup(ctx, "alpha", "", "alpha-credit-pack")
	if err != nil || resolvedTopup == nil {
		t.Fatalf("resolve published top-up = %+v, error = %v", resolvedTopup, err)
	}

	checkout, err := sdk.Commerce.CreateCheckout(ctx, CreateCheckoutInput{
		SubjectID:      actorID,
		AccountID:      accountID,
		OfferKey:       "credit_pack",
		Type:           "credit_pack",
		Quantity:       int64Pointer(2),
		SuccessURL:     "https://app.example/success/{intentId}",
		CancelURL:      "https://app.example/cancel/{intentId}",
		IdempotencyKey: checkoutKey,
	})
	if err != nil {
		t.Fatalf("create top-up checkout: %v", err)
	}
	if checkout.Intent.ID == "" || checkout.Session.ID == "" || len(provider.checkoutCalls) != 1 {
		t.Fatalf("checkout = %+v, calls = %d", checkout, len(provider.checkoutCalls))
	}
	providerKey := "bursar:checkout:" + checkout.Intent.ID
	if checkout.Session.URL != "https://checkout.example/"+providerKey ||
		checkout.Session.ID != "session-"+providerKey ||
		provider.checkoutCalls[0].IdempotencyKey != providerKey {
		t.Fatalf("checkout provider identity = %+v, request = %+v", checkout.Session, provider.checkoutCalls[0])
	}
	if checkout.Session.CustomerID != "cus-"+accountID {
		t.Fatalf("provider customer ID = %q", checkout.Session.CustomerID)
	}

	payment := BillingEvent{
		EventID:    "evt-" + runID + "-topup",
		Provider:   "alpha",
		Type:       BillingEventPaymentSucceeded,
		OccurredAt: time.Now().UTC(),
		AccountID:  accountID,
		Metadata:   map[string]any{"checkout_intent_id": checkout.Intent.ID},
		Payment: &BillingPayment{
			ProviderPaymentID: paymentID,
			AmountMinor:       1000,
			Currency:          "USD",
			Purpose:           "credit_topup",
			Status:            "succeeded",
			Refs:              &ProviderRef{PriceID: "alpha-credit-pack"},
		},
	}
	result, err := sdk.IngestBillingEvent(ctx, payment)
	if err != nil || !result.Handled || result.Action != "payment_succeeded" {
		t.Fatalf("top-up payment result = %+v, error = %v", result, err)
	}
	replay, err := sdk.IngestBillingEvent(ctx, payment)
	if err != nil || !replay.Handled || !replay.Duplicate {
		t.Fatalf("top-up replay = %+v, error = %v", replay, err)
	}

	balance, err := sdk.Credits.GetBalance(ctx, accountID)
	if err != nil {
		t.Fatalf("read top-up balance: %v", err)
	}
	if !balance.Balance.Equal(MustAmount("2469.135782")) {
		t.Fatalf("top-up balance = %s, want 2469.135782", balance.Balance)
	}
	lateFailure := payment
	lateFailure.EventID = "evt-" + runID + "-late-topup-failure"
	lateFailure.Type = BillingEventPaymentFailed
	lateFailure.OccurredAt = payment.OccurredAt.Add(time.Minute)
	failedPayment := *payment.Payment
	failedPayment.Status = "failed"
	lateFailure.Payment = &failedPayment
	lateResult, err := sdk.IngestBillingEvent(ctx, lateFailure)
	if err != nil || !lateResult.Ignored || lateResult.Action != "stale_payment_event" {
		t.Fatalf("settled top-up later failure = %+v, error=%v", lateResult, err)
	}
	if after, err := sdk.Credits.GetBalance(ctx, accountID); err != nil || !after.Balance.Equal(balance.Balance) {
		t.Fatalf("late failure changed settled balance = %+v, error=%v", after, err)
	}
	// Providers can redeliver the same payment under a new event ID. Event-level
	// deduplication alone must not issue a second credit grant.
	redeliveredPayment := payment
	redeliveredPayment.EventID = "evt-" + runID + "-topup-redelivery"
	redelivery, err := sdk.IngestBillingEvent(ctx, redeliveredPayment)
	if err != nil || !redelivery.Handled {
		t.Fatalf("payment identity redelivery = %+v, error = %v", redelivery, err)
	}
	balance, err = sdk.Credits.GetBalance(ctx, accountID)
	if err != nil || !balance.Balance.Equal(MustAmount("2469.135782")) {
		t.Fatalf("balance after payment identity redelivery = %s, error = %v; want 2469.135782", balance.Balance, err)
	}
	ledger, err := sdk.Credits.ListLedgerEntries(ctx, accountID, ListLedgerEntriesOptions{Limit: 10})
	if err != nil || len(ledger.Items) != 1 || ledger.NextCursor != nil {
		t.Fatalf("ledger after payment redelivery = %+v, error = %v; want one entry", ledger, err)
	}
	if !ledger.Items[0].Amount.Equal(MustAmount("2469.135782")) {
		t.Fatalf("top-up ledger amount = %s, want 2469.135782", ledger.Items[0].Amount)
	}
	status, err := sdk.Commerce.GetCheckoutStatus(ctx, checkout.Intent.ID, actorID)
	if err != nil || status.Status != CheckoutStatusSucceeded {
		t.Fatalf("checkout status = %+v, error = %v", status, err)
	}

	_, err = sdk.Commerce.CreateCheckout(ctx, CreateCheckoutInput{
		SubjectID:      actorID,
		AccountID:      accountID,
		OfferKey:       "credit_pack",
		Type:           "credit_pack",
		Quantity:       int64Pointer(3),
		SuccessURL:     "https://app.example/success/{intentId}",
		CancelURL:      "https://app.example/cancel/{intentId}",
		IdempotencyKey: checkoutKey,
	})
	if err == nil {
		t.Fatal("same checkout idempotency key accepted a different request")
	}
	if len(provider.checkoutCalls) != 1 {
		t.Fatalf("provider calls after checkout conflict = %d, want 1", len(provider.checkoutCalls))
	}

	refundEvent := func(eventID, refundID string, amount int64) BillingEvent {
		return BillingEvent{
			EventID:    eventID,
			Provider:   "alpha",
			Type:       BillingEventRefundCreated,
			OccurredAt: time.Now().UTC(),
			AccountID:  accountID,
			Refund: &BillingRefund{
				ProviderRefundID:  refundID,
				ProviderPaymentID: paymentID,
				AmountMinor:       amount,
				Currency:          "USD",
				Status:            "succeeded",
			},
		}
	}
	firstRefund, err := sdk.IngestBillingEvent(ctx, refundEvent("evt-"+runID+"-refund-1", "refund-"+runID+"-1", 123))
	if err != nil || !firstRefund.Handled || firstRefund.Action != "refund_clawback" {
		t.Fatalf("first refund = %+v, error = %v", firstRefund, err)
	}
	balance, err = sdk.Credits.GetBalance(ctx, accountID)
	if err != nil {
		t.Fatalf("read balance after first refund: %v", err)
	}
	if !balance.Balance.Equal(MustAmount("2165.432081")) {
		t.Fatalf("balance after first refund = %s, want 2165.432081", balance.Balance)
	}

	refundReplay, err := sdk.IngestBillingEvent(ctx, refundEvent("evt-"+runID+"-refund-1-replay", "refund-"+runID+"-1", 123))
	if err != nil || !refundReplay.Handled || refundReplay.Action != "refund_clawback" {
		t.Fatalf("refund identity replay = %+v, error = %v", refundReplay, err)
	}
	balance, err = sdk.Credits.GetBalance(ctx, accountID)
	if err != nil {
		t.Fatalf("read balance after refund replay: %v", err)
	}
	if !balance.Balance.Equal(MustAmount("2165.432081")) {
		t.Fatalf("balance after refund replay = %s, want 2165.432081", balance.Balance)
	}

	secondRefund, err := sdk.IngestBillingEvent(ctx, refundEvent("evt-"+runID+"-refund-2", "refund-"+runID+"-2", 456))
	if err != nil || !secondRefund.Handled || secondRefund.Action != "refund_clawback" {
		t.Fatalf("second refund = %+v, error = %v", secondRefund, err)
	}
	balance, err = sdk.Credits.GetBalance(ctx, accountID)
	if err != nil {
		t.Fatalf("read balance after second refund: %v", err)
	}
	if !balance.Balance.Equal(MustAmount("1039.506164")) {
		t.Fatalf("balance after second refund = %s, want 1039.506164", balance.Balance)
	}

	if _, err := sdk.IngestBillingEvent(ctx, refundEvent("evt-"+runID+"-refund-over", "refund-"+runID+"-over", 500)); err == nil {
		t.Fatal("over-refund was accepted")
	}
	balance, err = sdk.Credits.GetBalance(ctx, accountID)
	if err != nil {
		t.Fatalf("read balance after over-refund rejection: %v", err)
	}
	if !balance.Balance.Equal(MustAmount("1039.506164")) {
		t.Fatalf("balance changed after over-refund rejection = %s", balance.Balance)
	}
}

func TestPostgresSubscriptionLifecycleAndAccountProjection(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	provider := &financialProvider{name: "alpha", methods: []PaymentMethodInfo{{ID: "pm-1", Brand: "visa", Last4: "4242", ExpiryMonth: 12, ExpiryYear: 2030, IsDefault: true}}}
	sdk, _ := newFinancialSDK(t, ctx, config, provider)
	accountID := uuid.NewString()
	runID := uuid.NewString()
	subscriptionID := "sub-" + runID
	invoiceID := "inv-" + runID
	now := time.Now().UTC().Truncate(time.Second)
	periodEnd := now.Add(30 * 24 * time.Hour)

	customerEvent := BillingEvent{
		EventID:    "evt-" + runID + "-customer",
		Provider:   "alpha",
		Type:       BillingEventCustomerCreated,
		OccurredAt: now,
		AccountID:  accountID,
		Customer:   &BillingCustomer{ProviderCustomerID: "cus-" + runID, Email: "buyer@example.com"},
	}
	if result, err := sdk.IngestBillingEvent(ctx, customerEvent); err != nil || !result.Handled {
		t.Fatalf("customer event = %+v, error = %v", result, err)
	}

	subscription := &BillingSubscription{
		ProviderSubscriptionID: subscriptionID,
		Status:                 "active",
		Interval:               "month",
		IntervalCount:          1,
		PeriodStart:            &now,
		PeriodEnd:              &periodEnd,
		Refs:                   &ProviderRef{PriceID: "alpha-pro-month"},
	}
	created, err := sdk.IngestBillingEvent(ctx, BillingEvent{
		EventID:      "evt-" + runID + "-subscription-created",
		Provider:     "alpha",
		Type:         BillingEventSubscriptionCreated,
		OccurredAt:   now,
		AccountID:    accountID,
		Customer:     customerEvent.Customer,
		Subscription: subscription,
	})
	if err != nil || !created.Handled || created.Action != "subscription_created" {
		t.Fatalf("subscription create = %+v, error = %v", created, err)
	}
	plan, err := sdk.Credits.GetUserPlan(ctx, accountID)
	if err != nil || plan.PlanKey != "pro" {
		t.Fatalf("assigned plan = %+v, error = %v", plan, err)
	}
	active, err := sdk.Billing.GetActiveSubscription(ctx, accountID)
	if err != nil || active == nil || active.ProviderSubscriptionID != subscriptionID {
		t.Fatalf("active subscription = %+v, error = %v", active, err)
	}

	duplicate, err := sdk.IngestBillingEvent(ctx, BillingEvent{
		EventID:      "evt-" + runID + "-subscription-created",
		Provider:     "alpha",
		Type:         BillingEventSubscriptionCreated,
		OccurredAt:   now,
		AccountID:    accountID,
		Customer:     customerEvent.Customer,
		Subscription: subscription,
	})
	if err != nil || !duplicate.Handled || !duplicate.Duplicate {
		t.Fatalf("subscription duplicate = %+v, error = %v", duplicate, err)
	}

	paused := *subscription
	paused.Refs = nil
	paused.Status = ""
	pausedResult, err := sdk.IngestBillingEvent(ctx, BillingEvent{
		EventID:      "evt-" + runID + "-subscription-paused",
		Provider:     "alpha",
		Type:         BillingEventSubscriptionPaused,
		OccurredAt:   now.Add(time.Minute),
		AccountID:    accountID,
		Subscription: &paused,
	})
	if err != nil || !pausedResult.Handled {
		t.Fatalf("subscription pause = %+v, error = %v", pausedResult, err)
	}
	if got, err := sdk.Credits.GetUserPlan(ctx, accountID); err != nil || got.PlanKey != "" {
		t.Fatalf("plan after pause = %+v, error = %v", got, err)
	}

	resumed := paused
	resumed.Refs = nil
	resumedResult, err := sdk.IngestBillingEvent(ctx, BillingEvent{
		EventID:      "evt-" + runID + "-subscription-resumed",
		Provider:     "alpha",
		Type:         BillingEventSubscriptionResumed,
		OccurredAt:   now.Add(2 * time.Minute),
		AccountID:    accountID,
		Subscription: &resumed,
	})
	if err != nil || !resumedResult.Handled {
		t.Fatalf("subscription resume = %+v, error = %v", resumedResult, err)
	}
	if got, err := sdk.Credits.GetUserPlan(ctx, accountID); err != nil || got.PlanKey != "pro" {
		t.Fatalf("plan after resume = %+v, error = %v", got, err)
	}

	invoiceResult, err := sdk.IngestBillingEvent(ctx, BillingEvent{
		EventID:      "evt-" + runID + "-invoice-paid",
		Provider:     "alpha",
		Type:         BillingEventInvoicePaid,
		OccurredAt:   now.Add(3 * time.Minute),
		AccountID:    accountID,
		Subscription: &resumed,
		Invoice: &BillingInvoice{
			ProviderInvoiceID: invoiceID,
			Status:            "paid",
			Currency:          "USD",
			AmountPaidMinor:   2000,
			AmountDueMinor:    2000,
			PeriodStart:       &now,
			PeriodEnd:         &periodEnd,
		},
	})
	if err != nil || !invoiceResult.Handled {
		t.Fatalf("invoice event = %+v, error = %v", invoiceResult, err)
	}
	invoices, err := sdk.Billing.ListBillingInvoices(ctx, accountID, ListBillingInvoicesOptions{})
	if err != nil || len(invoices.Items) != 1 || invoices.Items[0].ProviderInvoiceID != invoiceID || invoices.Items[0].Status != "paid" {
		t.Fatalf("persisted invoices = %+v, error = %v", invoices, err)
	}

	overview, err := sdk.Commerce.GetAccountOverview(ctx, accountID)
	if err != nil {
		t.Fatalf("account overview: %v", err)
	}
	if overview.SubscriptionSummary.PlanKey != "pro" || overview.SubscriptionSummary.AccessState != "entitled" {
		t.Fatalf("subscription overview = %+v", overview.SubscriptionSummary)
	}
	if len(overview.PaymentMethods) != 1 || overview.PaymentMethods[0].Last4 != "4242" {
		t.Fatalf("payment methods = %+v", overview.PaymentMethods)
	}
	if len(overview.ProviderInvoices) != 1 || overview.ProviderInvoices[0].ProviderInvoiceID != invoiceID {
		t.Fatalf("provider invoices = %+v", overview.ProviderInvoices)
	}
}

func TestPostgresAutoRechargeAttemptAndWebhookReconciliation(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	runID := uuid.NewString()
	paymentID := "auto-payment-" + runID
	provider := &financialProvider{
		name:      "alpha",
		methods:   []PaymentMethodInfo{{ID: "pm-auto", Brand: "visa", Last4: "4242", ExpiryMonth: 12, ExpiryYear: 2030, IsDefault: true}},
		paymentID: paymentID,
	}
	sdk, _ := newFinancialSDK(t, ctx, config, provider)
	accountID := uuid.NewString()
	providerCustomerID := "cus-" + runID
	if err := sdk.Billing.UpsertCustomer(ctx, "alpha", providerCustomerID, accountID, "auto@example.com"); err != nil {
		t.Fatalf("persist auto-recharge customer: %v", err)
	}

	status, err := sdk.Commerce.AutoRecharge.Enable(ctx, AutoRechargeInput{AccountID: accountID, ReturnURL: "https://app.example/auto"})
	if err != nil {
		t.Fatalf("enable auto-recharge: %v", err)
	}
	if status == nil || !status.Enabled || status.State != AutoRechargeStateActive || status.PaymentMethodLast4 != "4242" || status.QuoteAmountMinor == nil || *status.QuoteAmountMinor != 500 {
		t.Fatalf("auto-recharge status = %+v", status)
	}
	if len(provider.chargeCalls) != 1 || provider.chargeCalls[0].CustomerID != providerCustomerID || provider.chargeCalls[0].PaymentMethodID != "pm-auto" {
		t.Fatalf("saved payment charge calls = %+v", provider.chargeCalls)
	}
	if count, err := sdk.Billing.CountAutoRechargeAttempts(ctx, accountID, time.Now().UTC().Add(-time.Hour)); err != nil || count != 1 {
		t.Fatalf("auto-recharge attempts = %d, error = %v", count, err)
	}

	if err := sdk.Billing.UpdateAutoRechargeAttemptByProviderPayment(ctx, AutoRechargeProviderPaymentUpdate{
		Provider:          "alpha",
		ProviderPaymentID: paymentID,
		State:             AutoRechargeAttemptSucceeded,
	}); err != nil {
		t.Fatalf("reconcile auto-recharge payment: %v", err)
	}
	profile, err := sdk.Billing.GetAutoRechargeProfile(ctx, accountID)
	if err != nil || profile == nil || profile.State != AutoRechargeStateActive || profile.Armed {
		t.Fatalf("reconciled auto-recharge profile = %+v, error = %v", profile, err)
	}

	result, err := sdk.IngestBillingEvent(ctx, BillingEvent{
		EventID:    "evt-" + runID + "-auto-payment-succeeded",
		Provider:   "alpha",
		Type:       BillingEventPaymentSucceeded,
		OccurredAt: time.Now().UTC(),
		AccountID:  accountID,
		Payment: &BillingPayment{
			ProviderPaymentID: paymentID,
			AmountMinor:       500,
			Currency:          "USD",
			Purpose:           "credit_topup",
			Status:            "succeeded",
			Refs:              &ProviderRef{PriceID: "alpha-credit-pack"},
		},
	})
	if err != nil || !result.Handled {
		t.Fatalf("auto-recharge payment event = %+v, error = %v", result, err)
	}
	balance, err := sdk.Credits.GetBalance(ctx, accountID)
	if err != nil || !balance.Balance.Equal(MustAmount("1234.567891")) {
		t.Fatalf("auto-recharge balance = %s, error = %v", balance.Balance, err)
	}
	decision, err := sdk.Commerce.AutoRecharge.ProcessIfNeeded(ctx, AutoRechargeInput{AccountID: accountID, ReturnURL: "https://app.example/auto"})
	if err != nil || decision.Outcome != AutoRechargeOutcomeAboveThreshold {
		t.Fatalf("above-threshold decision = %+v, error = %v", decision, err)
	}
	if err := sdk.Commerce.AutoRecharge.Disable(ctx, accountID); err != nil {
		t.Fatalf("disable auto-recharge: %v", err)
	}
	disabled, err := sdk.Commerce.AutoRecharge.ProcessIfNeeded(ctx, AutoRechargeInput{AccountID: accountID, ReturnURL: "https://app.example/auto"})
	if err != nil || disabled.Outcome != AutoRechargeOutcomeDisabled {
		t.Fatalf("disabled decision = %+v, error = %v", disabled, err)
	}
}

func TestPostgresOutboxRecoveryIsTenantScopedAndReplaySafe(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	runID := uuid.NewString()
	topic := "test.financial." + runID
	firstID := seedFinancialOutboxEvent(t, ctx, config, topic, "dead_letter", 1, "outbox-"+runID+"-complete")
	secondID := seedFinancialOutboxEvent(t, ctx, config, topic, "dead_letter", 1, "outbox-"+runID+"-fail")

	client, err := NewPostgresClient(ctx, config.databaseURL, PostgresClientOptions{
		TenantID:            config.tenantID,
		AccessRole:          PostgresAccessRoleOperator,
		ProviderEnvironment: config.providerEnvironment,
		MaxConnections:      2,
	})
	if err != nil {
		t.Fatalf("construct operator outbox client: %v", err)
	}
	t.Cleanup(func() { _ = client.Close() })
	repository, err := NewPostgresStorageRepository(client)
	if err != nil {
		t.Fatalf("construct outbox repository: %v", err)
	}

	stats, err := repository.Stats(ctx)
	if err != nil {
		t.Fatalf("read outbox stats: %v", err)
	}
	if stats.DeadLetterCount < 2 {
		t.Fatalf("dead-letter count = %d, want at least 2", stats.DeadLetterCount)
	}
	page, err := repository.ListDeadLetters(ctx, OutboxDeadLetterListOptions{Limit: 1})
	if err != nil || len(page.Items) != 1 || page.NextCursor == nil {
		t.Fatalf("dead-letter page = %+v, error = %v", page, err)
	}

	if ok, err := repository.Requeue(ctx, firstID); err != nil || !ok {
		t.Fatalf("requeue first event = %v, error = %v", ok, err)
	}
	if ok, err := repository.Requeue(ctx, firstID); err != nil || ok {
		t.Fatalf("requeue replay = %v, error = %v, want false", ok, err)
	}
	claimed, err := repository.Claim(ctx, []string{topic}, 1, 60)
	if err != nil || len(claimed) != 1 || claimed[0].EventID != firstID {
		t.Fatalf("claimed event = %+v, error = %v", claimed, err)
	}
	if ok, err := repository.Renew(ctx, claimed[0], 60); err != nil || !ok {
		t.Fatalf("renew claim = %v, error = %v", ok, err)
	}
	if ok, err := repository.Complete(ctx, claimed[0]); err != nil || !ok {
		t.Fatalf("complete claim = %v, error = %v", ok, err)
	}
	if ok, err := repository.Complete(ctx, claimed[0]); err != nil || ok {
		t.Fatalf("complete replay = %v, error = %v, want false", ok, err)
	}

	if ok, err := repository.Requeue(ctx, secondID); err != nil || !ok {
		t.Fatalf("requeue second event = %v, error = %v", ok, err)
	}
	failed, err := repository.Claim(ctx, []string{topic}, 1, 60)
	if err != nil || len(failed) != 1 || failed[0].EventID != secondID {
		t.Fatalf("claimed second event = %+v, error = %v", failed, err)
	}
	if ok, err := repository.Fail(ctx, failed[0], "outbox_delivery_failed:RuntimeError", 1, 1); err != nil || !ok {
		t.Fatalf("fail claim = %v, error = %v", ok, err)
	}

	if config.secondaryTenantID == "" {
		if os.Getenv("BURSAR_REQUIRE_POSTGRES_TESTS") == "1" {
			t.Fatal("BURSAR_SECONDARY_TENANT_ID is required for the tenant-scoped outbox test")
		}
		return
	}
	secondaryClient, err := NewPostgresClient(ctx, config.databaseURL, PostgresClientOptions{
		TenantID:            config.secondaryTenantID,
		AccessRole:          PostgresAccessRoleOperator,
		ProviderEnvironment: config.providerEnvironment,
		MaxConnections:      2,
	})
	if err != nil {
		t.Fatalf("construct secondary outbox client: %v", err)
	}
	t.Cleanup(func() { _ = secondaryClient.Close() })
	secondaryRepository, err := NewPostgresStorageRepository(secondaryClient)
	if err != nil {
		t.Fatalf("construct secondary outbox repository: %v", err)
	}
	if _, err := secondaryRepository.Stats(ctx); err != nil {
		t.Fatalf("secondary tenant outbox stats: %v", err)
	}
	if ok, err := secondaryRepository.Requeue(ctx, secondID); err != nil || ok {
		t.Fatalf("secondary tenant requeue of primary event = %v, error = %v, want false", ok, err)
	}
}

func seedFinancialOutboxEvent(t *testing.T, ctx context.Context, config postgresIntegrationConfig, topic, status string, attempts int, key string) string {
	t.Helper()
	connection, err := pgx.Connect(ctx, config.databaseURL)
	if err != nil {
		t.Fatalf("connect to seed outbox event: %v", err)
	}
	t.Cleanup(func() { _ = connection.Close(ctx) })
	if _, err := connection.Exec(ctx, "SELECT set_config('bursar.tenant_id', $1, true)", config.tenantID); err != nil {
		t.Fatalf("set outbox tenant: %v", err)
	}
	if _, err := connection.Exec(ctx, "SELECT set_config('bursar.provider_environment', $1, true)", string(config.providerEnvironment)); err != nil {
		t.Fatalf("set outbox provider environment: %v", err)
	}
	if _, err := connection.Exec(ctx, "SELECT set_config('bursar.mutation_context', 'internal', true)"); err != nil {
		t.Fatalf("set outbox mutation context: %v", err)
	}
	var eventID int64
	err = connection.QueryRow(ctx, `
		INSERT INTO bursar.event_outbox(
			tenant_id, topic, aggregate_type, aggregate_id, idempotency_key,
			status, attempt_count, last_error, created_at
		)
		VALUES ($1::uuid, $2, 'credit_usage_charge', $3::uuid,
			$4, $5, $6, 'outbox_delivery_failed:RuntimeError', now())
		RETURNING id
	`, config.tenantID, topic, uuid.NewString(), key, status, attempts).Scan(&eventID)
	if err != nil {
		t.Fatalf("seed outbox event: %v", err)
	}
	return strconv.FormatInt(eventID, 10)
}

func TestPostgresCheckoutSubscriptionPinsFirstPayment(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	provider := &financialProvider{name: "alpha"}
	sdk, store := newFinancialSDK(t, ctx, config, provider)
	accountID, actorID, runID := uuid.NewString(), uuid.NewString(), uuid.NewString()
	for _, invalid := range []CheckoutIntentCreate{
		{SubjectID: actorID, AccountID: "invalid-account", Provider: "alpha", CheckoutKind: "subscription", ProductKey: "pro_month", Quantity: 1, IdempotencyKey: "invalid-account-" + runID},
		{SubjectID: actorID, AccountID: accountID, Provider: "alpha", CheckoutKind: "subscription", ProductKey: "pro_month", Quantity: 1, IdempotencyKey: "invalid-revision-" + runID, ExpectedRevisionID: "invalid-revision"},
	} {
		if _, err := store.CreateOrGetCheckoutIntent(ctx, invalid); err == nil {
			t.Fatal("invalid checkout identifiers accepted")
		}
	}
	checkout, err := sdk.Commerce.CreateCheckout(ctx, CreateCheckoutInput{
		SubjectID: actorID, AccountID: accountID, OfferKey: "pro_month", Type: "subscription",
		SuccessURL: "https://app.example/success/{intentId}", CancelURL: "https://app.example/cancel/{intentId}",
		IdempotencyKey: "pinned-subscription-" + runID,
	})
	if err != nil {
		t.Fatalf("create checkout: %v", err)
	}
	changed := financialCatalogConfig(t)
	delete(changed["commerce"].(map[string]any)["offers"].(map[string]any), "pro_month")
	if _, err := sdk.Catalog.PublishAndActivate(ctx, changed, "retire-checkout-offer-"+runID, newAssignmentsRollout(changed)); err != nil {
		t.Fatalf("retire checkout offer: %v", err)
	}
	base := BillingEvent{Provider: "alpha", Type: BillingEventPaymentSucceeded, OccurredAt: time.Now().UTC(), AccountID: accountID,
		Metadata:     map[string]any{"checkout_intent_id": checkout.Intent.ID},
		Payment:      &BillingPayment{ProviderPaymentID: "payment-" + runID, AmountMinor: 2000, Currency: "USD", Purpose: "subscription", Status: "succeeded"},
		Subscription: &BillingSubscription{ProviderSubscriptionID: "sub-" + runID, Status: "active", Refs: &ProviderRef{PriceID: "alpha-pro-month"}},
	}
	for _, tc := range []struct {
		name string
		edit func(*BillingEvent)
	}{
		{"invalid intent type", func(e *BillingEvent) { e.Metadata = map[string]any{"checkout_intent_id": 7} }},
		{"invalid intent uuid", func(e *BillingEvent) { e.Metadata = map[string]any{"checkout_intent_id": "bad-id"} }},
		{"wrong account", func(e *BillingEvent) { e.AccountID = uuid.NewString() }},
		{"missing refs", func(e *BillingEvent) { e.Subscription.Refs = nil }},
		{"wrong price", func(e *BillingEvent) { e.Subscription.Refs = &ProviderRef{PriceID: "wrong-price"} }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			event := base
			subscription := *base.Subscription
			event.Subscription = &subscription
			event.EventID = "reject-" + tc.name + runID
			tc.edit(&event)
			if _, err := store.ProcessBillingEvent(ctx, event, event.AccountID); err == nil {
				t.Fatalf("%s was accepted", tc.name)
			}
		})
	}
	base.EventID = "payment-first-" + runID
	result, err := store.ProcessBillingEvent(ctx, base, accountID)
	if err != nil || !result.Handled {
		t.Fatalf("payment first = %+v, %v", result, err)
	}
	stored, err := store.GetBillingSubscriptionByProvider(ctx, "alpha", base.Subscription.ProviderSubscriptionID)
	if err != nil || stored == nil || stored.OfferKey != "pro_month" || stored.PlanKey != "pro" {
		t.Fatalf("pinned subscription = %+v, %v", stored, err)
	}
}

func TestPostgresCheckoutIntentReplayAndTransitions(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	_, store := newFinancialSDK(t, ctx, config, &financialProvider{name: "alpha"})
	actor, account, key := uuid.NewString(), uuid.NewString(), "intent-replay-"+uuid.NewString()
	input := CheckoutIntentCreate{SubjectID: actor, AccountID: account, Provider: "alpha", CheckoutKind: "credit_topup", ProductKey: "credit_pack", Quantity: 1, IdempotencyKey: key}
	intent, err := store.CreateOrGetCheckoutIntent(ctx, input)
	if err != nil {
		t.Fatalf("create intent: %v", err)
	}
	replay, err := store.CreateOrGetCheckoutIntent(ctx, input)
	if err != nil || replay.ID != intent.ID {
		t.Fatalf("replay = %+v, %v", replay, err)
	}
	found, catalog, err := store.FindCheckoutIntent(ctx, actor, key, "alpha")
	if err != nil || found == nil || found.ID != intent.ID || catalog == nil {
		t.Fatalf("find = %+v, %v, %v", found, catalog, err)
	}
	otherProvider, _, err := store.FindCheckoutIntent(ctx, actor, key, "other-provider")
	if err != nil || otherProvider == nil || otherProvider.ID != intent.ID {
		t.Fatalf("wrong-provider replay winner = %+v, %v", otherProvider, err)
	}
	missing, _, err := store.FindCheckoutIntent(ctx, actor, key+"-missing", "alpha")
	if err != nil || missing != nil {
		t.Fatalf("missing checkout = %+v, %v", missing, err)
	}
	if _, _, err := store.FindCheckoutIntent(ctx, "bad-actor", key, "alpha"); err == nil {
		t.Fatal("invalid actor accepted")
	}
	if err := store.UpdateCheckoutIntent(ctx, intent.ID, account, CheckoutIntentUpdate{Status: "completed"}); err == nil {
		t.Fatal("billed account changed actor-owned checkout")
	}
	if err := store.UpdateCheckoutIntent(ctx, intent.ID, actor, CheckoutIntentUpdate{Status: "completed"}); err != nil {
		t.Fatalf("complete intent: %v", err)
	}
	if err := store.UpdateCheckoutIntent(ctx, intent.ID, actor, CheckoutIntentUpdate{Status: "open"}); err == nil {
		t.Fatal("terminal checkout reopened")
	}
	input.Quantity = 2
	if _, err := store.CreateOrGetCheckoutIntent(ctx, input); err == nil {
		t.Fatal("different checkout request replayed")
	}
	input.IdempotencyKey = key + "-missing-product"
	input.ProductKey = "missing-product"
	if _, err := store.CreateOrGetCheckoutIntent(ctx, input); err == nil {
		t.Fatal("missing catalog product accepted")
	}
}

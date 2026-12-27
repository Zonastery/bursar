// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package bursar

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/google/uuid"
)

func paddleCatalog(t *testing.T) map[string]any {
	t.Helper()
	document := financialCatalogConfig(t)
	c := document["commerce"].(map[string]any)
	c["providers"].(map[string]any)["paddle"] = map[string]any{"type": "paddle"}
	for key, price := range map[string]string{"credit_pack": "pri_pack", "pro_month": "pri_month"} {
		offer := c["offers"].(map[string]any)[key].(map[string]any)
		offer["providers"].(map[string]any)["paddle"] = map[string]any{
			"price_id": map[string]any{"test": price, "live": price + "live"},
		}
	}
	return document
}

type dispatchStore struct {
	*checkoutStoreStub
	called bool
}

func TestPaddleCatalog(t *testing.T) {
	document := paddleCatalog(t)
	offer := document["commerce"].(map[string]any)["offers"].(map[string]any)["pro_month"].(map[string]any)
	offer["trial"] = map[string]any{"unit": "week", "count": 2}
	if _, err := LoadConfigFromMap(document); err != nil {
		t.Fatal(err)
	}
	offer["trial"] = map[string]any{"unit": "month", "count": 1}
	if _, err := LoadConfigFromMap(document); err == nil {
		t.Fatal("unsupported trial interval accepted")
	}
	delete(offer, "trial")
	offer["providers"].(map[string]any)["paddle"].(map[string]any)["type"] = "stripe_price"
	if _, err := LoadConfigFromMap(document); err == nil {
		t.Fatal("mismatched price reference accepted")
	}
}

func (s *dispatchStore) ClaimCheckoutDispatch(_ context.Context, id string) (bool, error) {
	if id != s.intent.ID {
		return false, errors.New("wrong intent")
	}
	if s.called {
		return false, nil
	}
	s.called = true
	return true, nil
}

func TestPaddleCheckoutDispatch(t *testing.T) {
	ctx := t.Context()
	store := &checkoutStoreStub{config: paddleCatalog(t)}
	p := &checkoutProviderStub{name: "paddle", err: errors.New("connection reset")}
	svc := newCheckoutService(t, store, map[string]*checkoutProviderStub{"paddle": p}, time.Hour)
	in := CreateCheckoutInput{SubjectID: "subject", AccountID: "account", OfferKey: "credit_pack", SuccessURL: "https://app.test/success", CancelURL: "https://app.test/cancel", IdempotencyKey: "key"}
	if _, err := svc.CreateCheckout(ctx, in); err == nil || p.request.ProductID != "" {
		t.Fatal("dispatched without a durable claim")
	}
	svc.store = &dispatchStore{checkoutStoreStub: store}
	if _, err := svc.CreateCheckout(ctx, in); !errors.Is(err, p.err) || p.request.ProductID != "pri_pack" {
		t.Fatalf("checkout %+v, %v", p.request, err)
	}
	p.err = nil
	if _, err := svc.CreateCheckout(ctx, in); err == nil {
		t.Fatal("replayed ambiguous provider call")
	} else if typed, ok := AsBursarError(err); !ok || typed.Code != ErrorCodeCheckoutConflict || !typed.Indeterminate {
		t.Fatalf("unexpected error: %v", err)
	}
}

func TestPaddleRejectsUnverifiableEventsBeforeClaim(t *testing.T) {
	store := &billingLifecycleStoreStub{environment: ProviderEnvironmentTest}
	service := newBillingLifecycleService(t, store)
	checkout := BillingEvent{
		Type: BillingEventCheckoutExpired, AccountID: uuid.NewString(),
		Metadata: map[string]any{"paddle_transaction_id": "txn_1", "checkout_intent_id": uuid.NewString()},
	}
	for _, event := range []BillingEvent{
		checkout,
		{Type: BillingEventCheckoutExpired},
		{Type: BillingEventSubscriptionUpdated, Subscription: &BillingSubscription{ProviderSubscriptionID: "sub_1", Status: "active"}},
		{Type: BillingEventDisputeCreated, Dispute: &BillingDispute{ProviderPaymentID: "txn_1", ProviderDisputeID: "txn_1", Status: "needs_response"}},
	} {
		event.Provider, event.EventID, event.OccurredAt = "paddle", uuid.NewString(), time.Now()
		if err := event.Validate(); err != nil {
			t.Fatal(err)
		}
		if _, err := service.Ingest(t.Context(), event); err == nil || store.claimed != nil {
			t.Fatalf("unverifiable %s reached claim", event.Type)
		}
	}
}

func TestPostgresPaddleCheckoutSettlement(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	sdk, store := newFinancialSDK(t, ctx, config, &financialProvider{name: "paddle"})
	document := paddleCatalog(t)
	if _, err := sdk.Catalog.PublishAndActivate(ctx, document, "go-paddle", newAssignmentsRollout(document)); err != nil {
		t.Fatal(err)
	}
	account, actor := uuid.NewString(), uuid.NewString()
	txn := "txn_" + uuid.NewString()
	intent, err := store.CreateOrGetCheckoutIntent(ctx, CheckoutIntentCreate{
		SubjectID: actor, AccountID: account, Provider: "paddle", CheckoutKind: "credit_topup",
		ProductKey: "credit_pack", Quantity: 2, IdempotencyKey: uuid.NewString(), ExpiresAt: time.Now().Add(time.Hour),
	})
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []bool{true, false} {
		if claimed, err := store.ClaimCheckoutDispatch(ctx, intent.ID); err != nil || claimed != want {
			t.Fatalf("dispatch claim %v, %v", claimed, err)
		}
	}
	receipt := BillingEvent{
		Provider: "paddle", EventID: uuid.NewString(), Type: BillingEventPaymentSucceeded, AccountID: account, OccurredAt: time.Now().UTC(),
		Customer: &BillingCustomer{ProviderCustomerID: "ctm_" + account},
		Payment:  &BillingPayment{ProviderPaymentID: txn, AmountMinor: 1000, TaxMinor: 200, Currency: "USD", Status: "succeeded", Purpose: "credit_topup", Refs: &ProviderRef{PriceID: "pri_pack"}},
		Metadata: map[string]any{"paddle_transaction_id": txn, "checkout_intent_id": intent.ID, "bursar_account_id": account},
	}
	assertPending := func(e BillingEvent) {
		t.Helper()
		if got, err := sdk.IngestBillingEvent(ctx, e); err != nil || got.Handled || !got.Retryable || got.Error != "subscription_lifecycle_pending" {
			t.Fatalf("pending: %+v, %v", got, err)
		}
	}
	assertPending(receipt)
	if err := store.UpdateCheckoutIntent(ctx, intent.ID, actor, CheckoutIntentUpdate{Status: "open", ProviderSessionID: txn, ProviderURL: "https://app.test/pay"}); err != nil {
		t.Fatal(err)
	}
	other := receipt
	other.AccountID = uuid.NewString()
	assertPending(other)
	refund := BillingEvent{Provider: "paddle", EventID: uuid.NewString(), Type: BillingEventRefundUpdated, OccurredAt: time.Now().UTC(), Refund: &BillingRefund{
		ProviderPaymentID: txn, ProviderRefundID: "adj_" + uuid.NewString(), AmountMinor: 1200, Currency: "USD", Status: "succeeded",
	}}
	assertPending(refund)
	assertPending(BillingEvent{
		Provider: "paddle", EventID: uuid.NewString(), Type: BillingEventDisputeCreated, OccurredAt: time.Now().UTC(),
		Dispute: &BillingDispute{ProviderPaymentID: txn, ProviderDisputeID: txn, Status: "needs_response"},
	})
	for _, duplicate := range []bool{false, true} {
		if got, err := sdk.IngestBillingEvent(ctx, receipt); err != nil || !got.Handled || got.Duplicate != duplicate {
			t.Fatalf("settlement %+v, %v", got, err)
		}
	}
	if customer, err := store.GetBillingCustomer(ctx, account, "paddle"); err != nil || customer == nil || customer.ProviderCustomerID != receipt.Customer.ProviderCustomerID {
		t.Fatalf("customer %+v, %v", customer, err)
	}
	if stored, err := store.GetBillingPaymentByProvider(ctx, "paddle", txn); err != nil || stored == nil || stored.ProviderInvoiceID != "" {
		t.Fatalf("top-up payment %+v, %v", stored, err)
	}
	if got, err := sdk.Credits.GetBalance(ctx, account); err != nil || !got.Balance.Equal(MustAmount("2469.135782")) {
		t.Fatalf("settled %+v, %v", got, err)
	}
	if got, err := sdk.IngestBillingEvent(ctx, refund); err != nil || got.Action != "refund_clawback" {
		t.Fatalf("refund %+v, %v", got, err)
	}
	if got, err := sdk.Credits.GetBalance(ctx, account); err != nil || !got.Balance.IsZero() {
		t.Fatalf("refunded %+v, %v", got, err)
	}
}

func TestPostgresPaddleSubscriptionOrdering(t *testing.T) {
	ctx, cancel, config := financialContext(t)
	defer cancel()
	p := &financialProvider{name: "paddle"}
	sdk, store := newFinancialSDK(t, ctx, config, p)
	document := paddleCatalog(t)
	if _, err := sdk.Catalog.PublishAndActivate(ctx, document, "go-paddle", newAssignmentsRollout(document)); err != nil {
		t.Fatal(err)
	}
	account := uuid.NewString()
	in := CreateCheckoutInput{SubjectID: account, AccountID: account, OfferKey: "pro_month", SuccessURL: "https://app.test/success", CancelURL: "https://app.test/cancel", IdempotencyKey: uuid.NewString()}
	session, err := sdk.Commerce.CreateCheckout(ctx, in)
	if err != nil || len(p.checkoutCalls) != 1 || p.checkoutCalls[0].ProductID != "pri_month" {
		t.Fatalf("checkout %+v, %v", session, err)
	}
	if replay, err := sdk.Commerce.CreateCheckout(ctx, in); err != nil || replay.Session.ID != session.Session.ID || len(p.checkoutCalls) != 1 {
		t.Fatalf("checkout replay %+v, %v", replay, err)
	}
	now := time.Now().UTC().Truncate(time.Second)
	txn := session.Session.ID
	sub := BillingSubscription{ProviderSubscriptionID: "sub_" + uuid.NewString(), Status: "active", PeriodStart: &now, PeriodEnd: new(now.Add(30 * 24 * time.Hour)), Interval: "month", IntervalCount: 1, Refs: &ProviderRef{PriceID: "pri_month"}}
	created := BillingEvent{
		Provider: "paddle", EventID: uuid.NewString(), Type: BillingEventSubscriptionCreated, OccurredAt: now, AccountID: account,
		Customer: &BillingCustomer{ProviderCustomerID: session.Session.CustomerID}, Subscription: &sub,
		Metadata: map[string]any{"paddle_transaction_id": txn, "bursar_account_id": account, "checkout_intent_id": session.Intent.ID},
	}
	payment := created
	payment.Type = BillingEventPaymentSucceeded
	payment.EventID = uuid.NewString()
	payment.OccurredAt = now.Add(time.Second)
	payment.Subscription = new(sub)
	payment.Subscription.CyclePayment = new(true)
	payment.Payment = &BillingPayment{ProviderPaymentID: txn, AmountMinor: 2000, Currency: "USD", Purpose: "subscription", Status: "succeeded", Refs: sub.Refs}
	if got, err := sdk.IngestBillingEvent(ctx, payment); err != nil || !got.Retryable || got.Handled {
		t.Fatalf("out-of-order payment %+v, %v", got, err)
	}
	if got, err := sdk.IngestBillingEvent(ctx, created); err != nil || got.Action != "subscription_created" {
		t.Fatalf("created %+v, %v", got, err)
	}
	foreign := BillingEvent{
		Provider: "paddle", EventID: uuid.NewString(), Type: BillingEventSubscriptionUpdated,
		OccurredAt: now.Add(time.Second), AccountID: uuid.NewString(), Subscription: &sub,
	}
	if _, err := sdk.IngestBillingEvent(ctx, foreign); err == nil {
		t.Fatal("accepted a subscription for a different account")
	}
	if got, err := sdk.IngestBillingEvent(ctx, payment); err != nil || got.Action != "payment_succeeded" {
		t.Fatalf("payment %+v, %v", got, err)
	}
	if got, err := sdk.IngestBillingEvent(ctx, payment); err != nil || !got.Duplicate {
		t.Fatalf("duplicate %+v, %v", got, err)
	}
	if owned, err := store.HasBillingInvoice(ctx, account, "paddle", txn); err != nil || !owned {
		t.Fatalf("invoice %v, %v", owned, err)
	}
	if got, err := sdk.Credits.GetBalance(ctx, account); err != nil || !got.Balance.Equal(MustAmount("12.345678")) {
		t.Fatalf("subscription balance %+v, %v", got, err)
	}
}

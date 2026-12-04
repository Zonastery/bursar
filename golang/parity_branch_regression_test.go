// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package bursar

import (
	"context"
	"testing"
	"time"
)

func TestBillingLifecycleRejectsInternalClaimAndMismatchedStores(t *testing.T) {
	ctx := context.Background()
	store := &PostgresStore{}
	if _, err := store.ProcessBillingEvent(ctx, BillingEvent{BillingEventID: "internal"}, "account"); err == nil {
		t.Fatal("accepted an externally supplied claim identifier")
	}
	credits := &CreditsService{store: &PostgresStore{}}
	if _, err := store.processBillingEvent(ctx, BillingEvent{}, "account", credits, false, 0, "claim"); err == nil {
		t.Fatal("accepted unrelated billing and credit stores")
	}
}

func TestBillingPreferencesRejectMalformedRows(t *testing.T) {
	fields := []string{"subject_id", "auto_recharge", "overage_protection", "email_notifications", "usage_alerts", "invoice_reminders"}
	for _, missing := range fields {
		t.Run(missing, func(t *testing.T) {
			row := map[string]any{"subject_id": "account", "auto_recharge": true, "overage_protection": true, "email_notifications": true, "usage_alerts": true, "invoice_reminders": true}
			delete(row, missing)
			if _, err := commerceStateBillingPreferencesFromRow(row, "preferences"); err == nil {
				t.Fatalf("accepted row missing %s", missing)
			}
		})
	}
}

func TestSubscriptionChangeRejectsMissingIdentityFields(t *testing.T) {
	fields := []string{"id", "subscription_id", "to_offer_id", "to_catalog_revision_id"}
	for _, missing := range fields {
		t.Run(missing, func(t *testing.T) {
			row := map[string]any{"id": "1", "subscription_id": "sub", "to_offer_id": "offer", "to_catalog_revision_id": "revision"}
			delete(row, missing)
			if _, err := commerceStateSubscriptionChangeFromRow(context.Background(), nil, row, "stripe", "sub", "lookup"); err == nil {
				t.Fatalf("accepted row missing %s", missing)
			}
		})
	}
}

func TestOfferContextRejectsMalformedCatalogRows(t *testing.T) {
	for _, tc := range []struct {
		name  string
		key   string
		value any
	}{
		{"missing offer", "offer_key", nil},
		{"missing plan key", "plan_key", nil},
		{"missing plan id", "plan_id", nil},
		{"missing interval", "billing_unit", nil},
		{"invalid interval", "billing_unit", "fortnight"},
		{"invalid count", "billing_count", "invalid"},
		{"zero count", "billing_count", 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			row := map[string]any{"offer_key": "offer", "plan_key": "plan", "plan_id": "id", "billing_unit": "month", "billing_count": 1}
			if tc.value == nil {
				delete(row, tc.key)
			} else {
				row[tc.key] = tc.value
			}
			if _, _, _, _, _, err := commerceStateOfferContextRow(row, "offer"); err == nil {
				t.Fatalf("accepted malformed row: %v", row)
			}
		})
	}
}

func TestCheckoutStatusPersistsProviderTerminalStates(t *testing.T) {
	provider := &commerceStatusProvider{checkoutProviderStub: checkoutProviderStub{name: "stripe"}}
	store := &checkoutStoreStub{}
	service := newCommerceManagementTestService(t, store, provider)
	for _, tc := range []struct {
		provider, durable string
		status            CheckoutStatus
	}{
		{"expired", "expired", CheckoutStatusExpired},
		{"requires_payment_method", "failed", CheckoutStatusFailed},
	} {
		t.Run(tc.provider, func(t *testing.T) {
			provider.status = tc.provider
			got, err := service.resolveCheckoutStatus(context.Background(), CheckoutIntent{ID: "intent", Provider: "stripe", ProviderSessionID: "session", ExpiresAt: time.Now().Add(time.Hour)}, "subject")
			if err != nil || got != tc.status || store.updated.Status != tc.durable {
				t.Fatalf("status=%q durable=%q err=%v", got, store.updated.Status, err)
			}
		})
	}
}

func TestInvoiceLinkRejectsUnknownDocumentKind(t *testing.T) {
	service, _, _, account := commerceWavePlanFixture(t)
	_, err := service.GetInvoiceLink(context.Background(), GetInvoiceLinkInput{AccountID: account, Document: InvoiceDocumentLocator{Kind: "unknown"}})
	if err == nil {
		t.Fatal("accepted unknown invoice document kind")
	}
}

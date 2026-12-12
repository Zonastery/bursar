// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package bursar

import (
	"context"
	"testing"
)

type dodoInvoicePaymentStore struct {
	checkoutBillingStoreStub
	payment *BillingPaymentRecord
}

func (s *dodoInvoicePaymentStore) GetBillingPaymentByProvider(_ context.Context, _, _ string) (*BillingPaymentRecord, error) {
	return s.payment, nil
}

type dodoInvoiceProvider struct {
	commerceWaveProvider
	requested []string
}

func (p *dodoInvoiceProvider) GetInvoiceURL(_ context.Context, ref InvoiceReference) (string, error) {
	if ref.ProviderPaymentID == "" {
		return "", nil
	}
	p.requested = append(p.requested, ref.ProviderPaymentID)
	return "https://example.test/invoice", nil
}

func TestDodoInvoiceRequiresOwnedPaymentRelationship(t *testing.T) {
	ctx := context.Background()
	account := "account-1"
	state := &commerceWaveState{invoices: []BillingInvoice{{ProviderInvoiceID: "pay-1", Provider: "dodo", AccountID: account, Status: "paid"}}}
	store := &dodoInvoicePaymentStore{}
	provider := &dodoInvoiceProvider{commerceWaveProvider: commerceWaveProvider{checkoutProviderStub: checkoutProviderStub{name: "dodo"}}}
	registry, err := NewProviderRegistry(ProviderFactoryContext{ProviderEnvironment: ProviderEnvironmentTest}, map[string]ProviderFactory{"dodo": func(context.Context, ProviderFactoryContext) (PaymentProvider, error) { return provider, nil }})
	if err != nil {
		t.Fatal(err)
	}
	credits := &commerceWaveCreditStore{}
	service := &CommerceService{billing: &BillingService{store: store}, state: state, providers: registry, credits: &CreditsService{store: credits}}
	input := GetInvoiceLinkInput{AccountID: account, Document: InvoiceDocumentLocator{Kind: "provider_invoice", Provider: "dodo", ProviderDocumentID: "pay-1"}}
	valid := BillingPaymentRecord{Provider: "dodo", ProviderPaymentID: "pay-1", ProviderInvoiceID: "pay-1", AccountID: account}
	store.payment = &valid
	state.invoiceListCalls = 0
	if _, err := service.GetInvoiceLink(ctx, input); err != nil {
		t.Fatalf("linked direct invoice: %v", err)
	}
	if state.invoiceListCalls != 0 {
		t.Fatalf("direct invoice was listed %d times", state.invoiceListCalls)
	}
	if len(provider.requested) != 1 || provider.requested[0] != "pay-1" {
		t.Fatalf("direct invoice payment calls %v", provider.requested)
	}
	for _, bad := range []BillingPaymentRecord{
		{Provider: "other", ProviderPaymentID: "pay-1", ProviderInvoiceID: "pay-1", AccountID: account},
		{Provider: "dodo", ProviderPaymentID: "pay-1", ProviderInvoiceID: "pay-1", AccountID: "other"},
		{Provider: "dodo", ProviderPaymentID: "pay-1", AccountID: account},
	} {
		store.payment = &bad
		if _, err := service.GetInvoiceLink(ctx, input); err == nil {
			t.Fatalf("accepted unowned or unlinked payment: %+v", bad)
		}
		if len(provider.requested) != 1 {
			t.Fatalf("invalid payment reached provider: %v", provider.requested)
		}
	}
	state.invoices = []BillingInvoice{{ProviderInvoiceID: "invoice-old", Provider: "dodo", AccountID: account, Status: "paid"}}
	collision := valid
	collision.ProviderPaymentID = "invoice-old"
	collision.ProviderInvoiceID = ""
	store.payment = &collision
	input.Document.ProviderDocumentID = "invoice-old"
	if _, err := service.GetInvoiceLink(ctx, input); err == nil {
		t.Fatal("accepted historical unlinked invoice")
	}
	if len(provider.requested) != 1 {
		t.Fatal("unlinked invoice reached provider")
	}
	credits.entry = &LedgerEntry{EntryID: "ledger-1", AccountID: account, Metadata: CreditMetadata{"provider": "dodo", "provider_document_id": "invoice-old", "provider_payment_id": "pay-1"}}
	ledgerInput := GetInvoiceLinkInput{AccountID: account, Document: InvoiceDocumentLocator{Kind: "ledger_entry", LedgerEntryID: "ledger-1"}}
	linked := valid
	linked.ProviderInvoiceID = "invoice-old"
	store.payment = &linked
	if _, err := service.GetInvoiceLink(ctx, ledgerInput); err != nil {
		t.Fatal(err)
	}
	if provider.requested[len(provider.requested)-1] != "pay-1" {
		t.Fatalf("ledger lookup used wrong provider ID: %v", provider.requested)
	}
	linked.ProviderInvoiceID = ""
	if _, err := service.GetInvoiceLink(ctx, ledgerInput); err == nil {
		t.Fatal("accepted unrelated invoice for ledger payment")
	}
	credits.entry.Metadata = CreditMetadata{"provider": "dodo", "provider_document_id": "invoice-old", "provider_payment_id": "invoice-old"}
	store.payment = &collision
	if _, err := service.GetInvoiceLink(ctx, ledgerInput); err == nil {
		t.Fatal("accepted unlinked payment ID collision for ledger invoice")
	}
	if len(provider.requested) != 2 {
		t.Fatal("unlinked ledger payment reached provider")
	}
	state.invoices = nil
	credits.entry.Metadata = CreditMetadata{"provider": "dodo", "provider_payment_id": "pay-1"}
	store.payment = &linked
	if _, err := service.GetInvoiceLink(ctx, ledgerInput); err != nil {
		t.Fatal(err)
	}
	linked.AccountID = "account-2"
	if _, err := service.GetInvoiceLink(ctx, ledgerInput); err == nil {
		t.Fatal("accepted another account's ledger payment")
	}
}

// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package bursar

import (
	"context"
	"errors"
	"slices"
	"strings"
	"testing"
	"time"
)

type commerceWaveCreditStore struct {
	CreditStore
	active     *CatalogRevision
	plan       GetUserPlanResult
	balance    BalanceResult
	balanceErr error
	entry      *LedgerEntry
}

func (s *commerceWaveCreditStore) GetActiveCatalog(context.Context) (*CatalogRevision, error) {
	return s.active, nil
}

func (s *commerceWaveCreditStore) GetUserPlan(context.Context, string) (GetUserPlanResult, error) {
	return s.plan, nil
}

func (s *commerceWaveCreditStore) GetBalance(context.Context, string) (BalanceResult, error) {
	if s.balanceErr != nil {
		return BalanceResult{}, s.balanceErr
	}
	return s.balance, nil
}

func (s *commerceWaveCreditStore) GetLedgerEntry(context.Context, string, string) (*LedgerEntry, error) {
	return s.entry, nil
}

type commerceWaveState struct {
	checkoutStoreStub
	subscription         *CommerceSubscription
	subscriptions        []CommerceSubscription
	offers               map[string]*BillingOffer
	openChange           *BillingSubscriptionChange
	createdChange        *BillingSubscriptionChangeCreate
	existingOnCreate     *BillingSubscriptionChange
	updatedChange        *BillingSubscriptionChangeUpdate
	invoices             []BillingInvoice
	invoiceListCalls     int
	createChangeErr      error
	getSubscriptionErr   error
	listSubscriptionsErr error
	resolveOfferErr      error
	getChangeErr         error
	updateChangeErr      error
	getCustomerErr       error
	listInvoicesErr      error
}

func (s *commerceWaveState) GetBillingCustomer(ctx context.Context, accountID, provider string) (*BillingCustomerRecord, error) {
	if s.getCustomerErr != nil {
		return nil, s.getCustomerErr
	}
	return s.checkoutStoreStub.GetBillingCustomer(ctx, accountID, provider)
}

func (s *commerceWaveState) GetBillingSubscription(_ context.Context, _ string, statuses []string) (*CommerceSubscription, error) {
	if s.getSubscriptionErr != nil {
		return nil, s.getSubscriptionErr
	}
	if s.subscription == nil || (statuses != nil && !slices.Contains(statuses, s.subscription.Status)) {
		return nil, nil
	}
	copy := *s.subscription
	return &copy, nil
}

func (s *commerceWaveState) ListBillingSubscriptions(context.Context, string) ([]CommerceSubscription, error) {
	if s.listSubscriptionsErr != nil {
		return nil, s.listSubscriptionsErr
	}
	if s.subscriptions != nil {
		return append([]CommerceSubscription(nil), s.subscriptions...), nil
	}
	if s.subscription == nil {
		return nil, nil
	}
	return []CommerceSubscription{*s.subscription}, nil
}

func (s *commerceWaveState) ResolveBillingOffer(_ context.Context, provider, productID, priceID, lookupKey string) (*BillingOffer, error) {
	if s.resolveOfferErr != nil {
		return nil, s.resolveOfferErr
	}
	for _, offer := range s.offers {
		if offer.Provider == provider && ((priceID != "" && offer.PriceID == priceID) || (productID != "" && offer.ProductID == productID) || (lookupKey != "" && offer.LookupKey == lookupKey)) {
			copy := *offer
			return &copy, nil
		}
	}
	return nil, nil
}

func (s *commerceWaveState) CreateBillingSubscriptionChange(_ context.Context, input BillingSubscriptionChangeCreate) (BillingSubscriptionChange, error) {
	if s.createChangeErr != nil {
		return BillingSubscriptionChange{}, s.createChangeErr
	}
	s.createdChange = &input
	if s.existingOnCreate != nil {
		return *s.existingOnCreate, nil
	}
	state := "awaiting_payment"
	if input.Effective == "renewal" {
		state = "scheduled"
	}
	change := BillingSubscriptionChange{ID: "change-1", Provider: input.Provider, SubscriptionID: "subscription-1", ToOfferID: input.ToOfferID, ToOfferKey: input.ToOfferKey, ToPlanKey: input.ToPlanKey, ToInterval: input.ToInterval, Effective: input.Effective, EffectiveAt: input.EffectiveAt, ProrationBehavior: input.ProrationBehavior, State: state, OperationKey: input.OperationKey, ProviderOperationID: "provider-operation", Region: strings.ToUpper(strings.TrimSpace(pointerText(input.Region))), QuoteFingerprint: input.QuoteFingerprint, Created: true, ErrorMessage: "provider_outcome_unknown"}
	s.openChange = &change
	copy := change
	return copy, nil
}

func (s *commerceWaveState) FindBillingSubscriptionChange(_ context.Context, _, _, key string) (*BillingSubscriptionChange, error) {
	if s.getChangeErr != nil {
		return nil, s.getChangeErr
	}
	if s.openChange == nil || s.openChange.OperationKey != key {
		return nil, nil
	}
	copy := *s.openChange
	return &copy, nil
}

func (s *commerceWaveState) GetOpenBillingSubscriptionChange(context.Context, string, string) (*BillingSubscriptionChange, error) {
	if s.getChangeErr != nil {
		return nil, s.getChangeErr
	}
	if s.openChange == nil {
		return nil, nil
	}
	copy := *s.openChange
	return &copy, nil
}

func (s *commerceWaveState) UpdateBillingSubscriptionChange(_ context.Context, id string, update BillingSubscriptionChangeUpdate) error {
	if s.updateChangeErr != nil {
		return s.updateChangeErr
	}
	s.updatedChange = &update
	if s.openChange == nil || s.openChange.ID != id {
		return errors.New("change not found")
	}
	if update.State != nil {
		s.openChange.State = *update.State
	}
	if update.ProviderOperationID != nil {
		s.openChange.ProviderOperationID = *update.ProviderOperationID
	}
	if update.ErrorMessage != nil {
		s.openChange.ErrorMessage = *update.ErrorMessage
	} else if update.State != nil && (*update.State == "scheduled" || *update.State == "awaiting_payment") {
		s.openChange.ErrorMessage = ""
	}
	return nil
}

func (s *commerceWaveState) ListBillingInvoices(context.Context, string, ListBillingInvoicesOptions) (BillingInvoicePage, error) {
	s.invoiceListCalls++
	if s.listInvoicesErr != nil {
		return BillingInvoicePage{}, s.listInvoicesErr
	}
	return BillingInvoicePage{Items: append([]BillingInvoice(nil), s.invoices...)}, nil
}
func (s *commerceWaveState) HasBillingInvoice(_ context.Context, account, provider, id string) (bool, error) {
	if s.listInvoicesErr != nil {
		return false, s.listInvoicesErr
	}
	for _, invoice := range s.invoices {
		if invoice.AccountID == account && invoice.Provider == provider && invoice.ProviderInvoiceID == id {
			return true, nil
		}
	}
	return false, nil
}

type commerceWaveProvider struct {
	checkoutProviderStub
	preview                PlanChangePreview
	previewErr             error
	changeErr              error
	onChange               func()
	changeRequests         []ProviderPlanChangeRequest
	cancelErr              error
	cancelKeys             []string
	reactivateErr          error
	reactivateKeys         []string
	scheduledErr           error
	scheduledCalls         []string
	portalURL              string
	subscriptionPortalArgs []string
	updateURL              string
	setupURL               string
	invoiceURL             string
	invoiceErr             error
}

func (p *commerceWaveProvider) PreviewPlanChange(context.Context, ProviderPlanChangeRequest) (PlanChangePreview, error) {
	return p.preview, p.previewErr
}

func (p *commerceWaveProvider) ChangePlan(_ context.Context, request ProviderPlanChangeRequest) (ProviderPlanChangeResult, error) {
	p.changeRequests = append(p.changeRequests, request)
	if p.onChange != nil {
		p.onChange()
	}
	return ProviderPlanChangeResult{ProviderOperationID: "provider-change"}, p.changeErr
}

func (p *commerceWaveProvider) CancelSubscription(_ context.Context, _, key string) error {
	p.cancelKeys = append(p.cancelKeys, key)
	return p.cancelErr
}

func (p *commerceWaveProvider) ReactivateSubscription(_ context.Context, _, key string) error {
	p.reactivateKeys = append(p.reactivateKeys, key)
	return p.reactivateErr
}

func (p *commerceWaveProvider) CancelScheduledPlanChange(_ context.Context, _, _, key string) error {
	p.scheduledCalls = append(p.scheduledCalls, key)
	return p.scheduledErr
}

func (p *commerceWaveProvider) CreateCustomerPortalSession(context.Context, string, string) (string, error) {
	return p.portalURL, nil
}

func (p *commerceWaveProvider) CreateSubscriptionPortalSession(_ context.Context, customer, subscription, returnURL string) (string, error) {
	p.subscriptionPortalArgs = []string{customer, subscription, returnURL}
	return "https://subscription.example", nil
}

func (p *commerceWaveProvider) CreateUpdatePaymentMethodSession(context.Context, string, string, string) (string, error) {
	return p.updateURL, nil
}

func (p *commerceWaveProvider) CreatePaymentMethodSetupSession(context.Context, string, string, string) (string, error) {
	return p.setupURL, nil
}

func (p *commerceWaveProvider) GetInvoiceURL(context.Context, InvoiceReference) (string, error) {
	return p.invoiceURL, p.invoiceErr
}

type commerceWavePaymentProvider struct{ checkoutProviderStub }

type commerceWavePreviewProvider struct {
	checkoutProviderStub
	preview PlanChangePreview
}

func (p *commerceWavePreviewProvider) PreviewPlanChange(context.Context, ProviderPlanChangeRequest) (PlanChangePreview, error) {
	return p.preview, nil
}

type commerceWavePlanProvider struct {
	checkoutProviderStub
	preview   PlanChangePreview
	changeErr error
}

type commerceWaveReactivationOnlyProvider struct {
	commerceWavePlanProvider
	called bool
}

func (p *commerceWaveReactivationOnlyProvider) ReactivateSubscription(context.Context, string, string) error {
	p.called = true
	return nil
}

func (p *commerceWavePlanProvider) PreviewPlanChange(context.Context, ProviderPlanChangeRequest) (PlanChangePreview, error) {
	return p.preview, nil
}

func (p *commerceWavePlanProvider) ChangePlan(context.Context, ProviderPlanChangeRequest) (ProviderPlanChangeResult, error) {
	return ProviderPlanChangeResult{}, p.changeErr
}

func newCommerceWaveService(t *testing.T, state *commerceWaveState, credits *commerceWaveCreditStore, provider PaymentProvider, config map[string]any) *CommerceService {
	t.Helper()
	registry, err := NewProviderRegistry(ProviderFactoryContext{ProviderEnvironment: ProviderEnvironmentTest}, map[string]ProviderFactory{
		"stripe": func(context.Context, ProviderFactoryContext) (PaymentProvider, error) { return provider, nil },
	})
	if err != nil {
		t.Fatal(err)
	}
	catalog := &CatalogService{store: credits}
	return &CommerceService{state: state, credits: &CreditsService{store: credits}, catalog: catalog, providers: registry, defaultProvider: "stripe", store: state}
}

func commerceWavePlanFixture(t *testing.T) (*CommerceService, *commerceWaveState, *commerceWaveProvider, string) {
	t.Helper()
	config := checkoutTestConfig(t)
	commerce := config["commerce"].(map[string]any)
	if offers, ok := commerce["offers"].(map[string]any); ok {
		if year, ok := offers["starter_year"].(map[string]any); ok {
			year["providers"] = map[string]any{"stripe": map[string]any{"type": "custom_object", "object_kind": "subscription", "external_id": "stripe-starter-year"}}
		}
	}
	credits := &commerceWaveCreditStore{active: &CatalogRevision{ID: "catalog-wave6", Version: 1, Config: config}, plan: GetUserPlanResult{PlanKey: "starter"}}
	provider := &commerceWaveProvider{checkoutProviderStub: checkoutProviderStub{name: "stripe"}, preview: PlanChangePreview{TotalAmount: MustAmount("12.340000"), SettlementAmount: MustAmount("12.340000"), Currency: "USD", EffectiveAt: time.Date(2026, 8, 20, 12, 0, 0, 0, time.UTC), NextBillingDate: timePtr(time.Date(2026, 9, 1, 12, 0, 0, 0, time.UTC)), LineItems: []PlanChangeLineItem{{ProductID: "starter-year", UnitPrice: MustAmount("12.340000"), Quantity: 1, ProrationFactor: MustAmount("1"), Currency: "usd", Tax: MustAmount("0"), Subtotal: MustAmount("12.340000")}}}, portalURL: "https://portal.example", updateURL: "https://update.example", setupURL: "https://setup.example", invoiceURL: "https://invoice.example"}
	state := &commerceWaveState{subscription: &CommerceSubscription{ID: "subscription-1", AccountID: "account-1", Provider: "stripe", ProviderSubscriptionID: "sub-1", ProviderCustomerID: "cus-1", PlanKey: "starter", OfferKey: "starter_month", Status: "active", Interval: "month"}, offers: map[string]*BillingOffer{"starter_year": {ID: "offer-year", Provider: "stripe", OfferKey: "starter_year", PlanKey: "starter", LookupKey: "stripe-starter-year", Interval: "year", IntervalCnt: 1}}}
	state.customers = map[string]*BillingCustomerRecord{"stripe": {Provider: "stripe", ProviderCustomerID: "cus-1", AccountID: "account-1"}}
	service := newCommerceWaveService(t, state, credits, provider, config)
	return service, state, provider, "account-1"
}

func timePtr(value time.Time) *time.Time { return &value }

func TestInvoiceLinkPropagatesOwnershipAndProviderErrors(t *testing.T) {
	ctx := context.Background()
	service, state, provider, account := commerceWavePlanFixture(t)
	input := GetInvoiceLinkInput{AccountID: account, Document: InvoiceDocumentLocator{Kind: "provider_invoice", Provider: "stripe", ProviderDocumentID: "invoice"}}
	state.listInvoicesErr = errors.New("ownership unavailable")
	if _, err := service.GetInvoiceLink(ctx, input); err == nil || err.Error() != "ownership unavailable" {
		t.Fatalf("ownership failure = %v", err)
	}
	state.listInvoicesErr = nil
	state.invoices = []BillingInvoice{{ProviderInvoiceID: "invoice", Provider: "stripe", AccountID: account}}
	provider.invoiceErr = errors.New("provider unavailable")
	if _, err := service.GetInvoiceLink(ctx, input); err == nil || err.Error() != "provider unavailable" {
		t.Fatalf("provider failure = %v", err)
	}
	provider.invoiceErr, provider.invoiceURL = nil, ""
	if _, err := service.GetInvoiceLink(ctx, input); err == nil {
		t.Fatal("empty invoice URL accepted")
	}
}

func TestCommercePlanChangeQuoteAndProviderLifecycle(t *testing.T) {
	ctx := context.Background()
	service, state, provider, accountID := commerceWavePlanFixture(t)
	preview, err := service.PreviewPlanChange(ctx, PreviewPlanChangeInput{AccountID: accountID, OfferKey: "starter_year"})
	if err != nil || preview.Preview == nil || preview.Classification != PlanChangeCadenceChange || !preview.Scheduled || preview.QuoteFingerprint == "" {
		t.Fatalf("plan preview = %+v, error = %v", preview, err)
	}
	fingerprint := preview.QuoteFingerprint
	provider.preview.TotalAmount = MustAmount("99.99")
	if _, err := service.ConfirmPlanChange(ctx, ConfirmPlanChangeInput{AccountID: accountID, OfferKey: "starter_year", QuoteFingerprint: fingerprint, OperationKey: "wave6-stale"}); err == nil {
		t.Fatal("stale plan quote accepted")
	}
	provider.preview.TotalAmount = MustAmount("12.340000")
	confirmed, err := service.ConfirmPlanChange(ctx, ConfirmPlanChangeInput{AccountID: accountID, OfferKey: "starter_year", QuoteFingerprint: fingerprint, OperationKey: "wave6-success"})
	if err != nil || !confirmed.Success || !confirmed.Pending || !confirmed.Scheduled || confirmed.EffectiveAt == nil || len(provider.changeRequests) != 1 {
		t.Fatalf("confirmed plan change = %+v, error = %v", confirmed, err)
	}
	if state.createdChange == nil || state.createdChange.Effective != "renewal" || state.createdChange.EffectiveAt != *confirmed.EffectiveAt {
		t.Fatalf("durable scheduled change = %+v, result = %+v", state.createdChange, confirmed)
	}
	if state.openChange.ProviderOperationID != "provider-change" {
		t.Fatalf("provider operation ID was not retained: %+v", state.openChange)
	}

	state.openChange = &BillingSubscriptionChange{ID: "pending", State: "scheduled", Effective: "renewal"}
	if _, err := service.ConfirmPlanChange(ctx, ConfirmPlanChangeInput{AccountID: accountID, OfferKey: "starter_year", QuoteFingerprint: fingerprint, OperationKey: "wave6-conflict"}); err == nil {
		t.Fatal("pending plan change conflict was ignored")
	}
	state.openChange = nil
	provider.changeErr = NewError("provider declined plan change", ErrorOptions{Code: ErrorCodeProviderResponseInvalid, Category: ErrorCategoryPaymentRequired})
	state.subscription.CancelAtPeriodEnd = true
	if _, err := service.ConfirmPlanChange(ctx, ConfirmPlanChangeInput{AccountID: accountID, OfferKey: "starter_year", QuoteFingerprint: fingerprint, OperationKey: "wave6-provider-failure"}); err == nil || len(provider.reactivateKeys) != 1 || len(provider.cancelKeys) != 1 {
		t.Fatalf("provider failure restoration: error=%v reactivate=%v cancel=%v", err, provider.reactivateKeys, provider.cancelKeys)
	}
	if state.updatedChange == nil || state.openChange == nil || state.openChange.State != "failed" {
		t.Fatalf("failed durable change = %+v update=%+v", state.openChange, state.updatedChange)
	}
}

func TestCommerceUnknownPlanChangeIsNotRestoredOrMarkedFailed(t *testing.T) {
	ctx := context.Background()
	service, state, provider, accountID := commerceWavePlanFixture(t)
	state.subscription.CancelAtPeriodEnd = true
	preview, err := service.PreviewPlanChange(ctx, PreviewPlanChangeInput{AccountID: accountID, OfferKey: "starter_year"})
	if err != nil {
		t.Fatal(err)
	}
	provider.changeErr = errors.New("connection lost after provider acceptance")
	_, err = service.ConfirmPlanChange(ctx, ConfirmPlanChangeInput{AccountID: accountID, OfferKey: "starter_year", QuoteFingerprint: preview.QuoteFingerprint, OperationKey: "unknown-change"})
	if err == nil || len(provider.changeRequests) != 1 || len(provider.cancelKeys) != 0 || state.openChange.State != "scheduled" || state.openChange.ErrorMessage != "provider_outcome_unknown" {
		t.Fatalf("unknown result: error=%v change=%+v cancel=%v", err, state.openChange, provider.cancelKeys)
	}
	if err := service.CancelScheduledPlanChange(ctx, accountID, "cancel-unknown"); err == nil || len(provider.scheduledCalls) != 0 {
		t.Fatalf("unknown scheduled change should not be cancelled: error=%v calls=%v", err, provider.scheduledCalls)
	}
	replay, err := service.ConfirmPlanChange(ctx, ConfirmPlanChangeInput{AccountID: accountID, OfferKey: "starter_year", QuoteFingerprint: preview.QuoteFingerprint, OperationKey: "unknown-change"})
	if err != nil || !replay.Pending || !replay.ProviderOutcomeUnknown || len(provider.changeRequests) != 1 {
		t.Fatalf("unknown change must remain fenced: result=%+v error=%v calls=%d", replay, err, len(provider.changeRequests))
	}
}

func TestCommercePlanChangeReplaysAppliedReceiptBeforeRepricing(t *testing.T) {
	ctx := context.Background()
	service, state, provider, accountID := commerceWavePlanFixture(t)
	preview, err := service.PreviewPlanChange(ctx, PreviewPlanChangeInput{AccountID: accountID, OfferKey: "starter_year"})
	if err != nil {
		t.Fatal(err)
	}
	input := ConfirmPlanChangeInput{AccountID: accountID, OfferKey: "starter_year", QuoteFingerprint: preview.QuoteFingerprint, OperationKey: "replay-applied"}
	if _, err := service.ConfirmPlanChange(ctx, input); err != nil {
		t.Fatal(err)
	}
	state.openChange.State = "applied"
	state.subscription.OfferID = state.openChange.ToOfferID
	provider.preview.TotalAmount = MustAmount("100")
	replayed, err := service.ConfirmPlanChange(ctx, input)
	if err != nil || !replayed.Success || replayed.Pending || !replayed.Unchanged || replayed.Scheduled || len(provider.changeRequests) != 1 {
		t.Fatalf("applied replay = %+v, error = %v, provider calls = %d", replayed, err, len(provider.changeRequests))
	}
	input.QuoteFingerprint = "different"
	if _, err := service.ConfirmPlanChange(ctx, input); err == nil {
		t.Fatal("changed quote was accepted for an existing operation")
	}
	input.QuoteFingerprint = preview.QuoteFingerprint
	region := "US"
	input.Region = &region
	if _, err := service.ConfirmPlanChange(ctx, input); err == nil {
		t.Fatal("changed region was accepted for an existing operation")
	}
	state.openChange.State = "failed"
	input.Region = nil
	if _, err := service.ConfirmPlanChange(ctx, input); err == nil {
		t.Fatal("failed operation was replayed as success")
	}
}

func TestCommercePlanChangeCreateRaceDoesNotCallProvider(t *testing.T) {
	ctx := context.Background()
	service, state, provider, accountID := commerceWavePlanFixture(t)
	preview, err := service.PreviewPlanChange(ctx, PreviewPlanChangeInput{AccountID: accountID, OfferKey: "starter_year"})
	if err != nil {
		t.Fatal(err)
	}
	state.existingOnCreate = &BillingSubscriptionChange{ToOfferKey: "starter_year", ToPlanKey: "starter", ToInterval: "year", QuoteFingerprint: preview.QuoteFingerprint, State: "scheduled", Effective: "renewal", ErrorMessage: "provider_outcome_unknown"}
	result, err := service.ConfirmPlanChange(ctx, ConfirmPlanChangeInput{AccountID: accountID, OfferKey: "starter_year", QuoteFingerprint: preview.QuoteFingerprint, OperationKey: "race"})
	if err != nil || !result.Pending || !result.ProviderOutcomeUnknown || len(provider.changeRequests) != 0 {
		t.Fatalf("create race result = %+v, error = %v, calls = %d", result, err, len(provider.changeRequests))
	}
}

func TestCommercePlanChangeWebhookWinsOverLateProviderFailure(t *testing.T) {
	ctx := context.Background()
	service, state, provider, accountID := commerceWavePlanFixture(t)
	state.subscription.CancelAtPeriodEnd = true
	preview, err := service.PreviewPlanChange(ctx, PreviewPlanChangeInput{AccountID: accountID, OfferKey: "starter_year"})
	if err != nil {
		t.Fatal(err)
	}
	provider.changeErr = NewError("declined", ErrorOptions{Code: ErrorCodeProviderResponseInvalid, Category: ErrorCategoryPaymentRequired})
	provider.onChange = func() { state.openChange.State = "applied" }
	result, err := service.ConfirmPlanChange(ctx, ConfirmPlanChangeInput{AccountID: accountID, OfferKey: "starter_year", QuoteFingerprint: preview.QuoteFingerprint, OperationKey: "webhook-wins"})
	if err != nil || !result.Unchanged || result.Pending || len(provider.cancelKeys) != 0 || state.openChange.State != "applied" {
		t.Fatalf("webhook race result = %+v, error = %v, cancellation = %v", result, err, provider.cancelKeys)
	}
}

func TestCommercePlanChangeProviderKeysAreSubscriptionScoped(t *testing.T) {
	ctx := context.Background()
	first, firstState, firstProvider, firstAccount := commerceWavePlanFixture(t)
	second, secondState, secondProvider, secondAccount := commerceWavePlanFixture(t)
	firstState.subscription.ProviderSubscriptionID = "subscription-one"
	secondState.subscription.ProviderSubscriptionID = "subscription-two"
	for _, fixture := range []struct {
		service *CommerceService
		account string
	}{{first, firstAccount}, {second, secondAccount}} {
		preview, err := fixture.service.PreviewPlanChange(ctx, PreviewPlanChangeInput{AccountID: fixture.account, OfferKey: "starter_year"})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := fixture.service.ConfirmPlanChange(ctx, ConfirmPlanChangeInput{AccountID: fixture.account, OfferKey: "starter_year", QuoteFingerprint: preview.QuoteFingerprint, OperationKey: "same-caller-key"}); err != nil {
			t.Fatal(err)
		}
	}
	firstKey, secondKey := firstProvider.changeRequests[0].IdempotencyKey, secondProvider.changeRequests[0].IdempotencyKey
	if firstKey == "" || secondKey == "" || firstKey == secondKey {
		t.Fatalf("provider keys collide: %q, %q", firstKey, secondKey)
	}
}

func TestCommercePlanChangeRestorationFailureRemainsOpen(t *testing.T) {
	ctx := context.Background()
	service, state, provider, accountID := commerceWavePlanFixture(t)
	state.subscription.CancelAtPeriodEnd = true
	provider.changeErr = NewError("declined", ErrorOptions{Code: ErrorCodeProviderResponseInvalid, Category: ErrorCategoryPaymentRequired})
	provider.cancelErr = errors.New("connection lost restoring cancellation")
	preview, err := service.PreviewPlanChange(ctx, PreviewPlanChangeInput{AccountID: accountID, OfferKey: "starter_year"})
	if err != nil {
		t.Fatal(err)
	}
	_, err = service.ConfirmPlanChange(ctx, ConfirmPlanChangeInput{AccountID: accountID, OfferKey: "starter_year", QuoteFingerprint: preview.QuoteFingerprint, OperationKey: "restore-fails"})
	if err == nil || len(provider.cancelKeys) != 1 || state.openChange.State != "scheduled" || state.openChange.ErrorMessage != "provider_outcome_unknown" {
		t.Fatalf("restoration failure: error=%v change=%+v cancel=%v", err, state.openChange, provider.cancelKeys)
	}
}

func TestCommercePlanChangeReactivationFailures(t *testing.T) {
	for _, tc := range []struct {
		name        string
		providerErr error
		wantState   string
		wantMessage string
	}{
		{"definitive decline", NewError("declined", ErrorOptions{Code: ErrorCodeProviderResponseInvalid, Category: ErrorCategoryPaymentRequired}), "failed", "declined"},
		{"timeout after acceptance", context.DeadlineExceeded, "scheduled", "provider_outcome_unknown"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx := context.Background()
			service, state, provider, accountID := commerceWavePlanFixture(t)
			state.subscription.CancelAtPeriodEnd = true
			provider.reactivateErr = tc.providerErr
			preview, err := service.PreviewPlanChange(ctx, PreviewPlanChangeInput{AccountID: accountID, OfferKey: "starter_year"})
			if err != nil {
				t.Fatal(err)
			}
			_, err = service.ConfirmPlanChange(ctx, ConfirmPlanChangeInput{AccountID: accountID, OfferKey: "starter_year", QuoteFingerprint: preview.QuoteFingerprint, OperationKey: "reactivation-failure"})
			if !errors.Is(err, tc.providerErr) || len(provider.changeRequests) != 0 || len(provider.cancelKeys) != 0 || state.openChange.State != tc.wantState || state.openChange.ErrorMessage != tc.wantMessage {
				t.Fatalf("reactivation error=%v change=%+v provider=%+v", err, state.openChange, provider)
			}
		})
	}
}

func TestCommercePlanChangeProviderSuccessWithPersistenceFailureRemainsOpen(t *testing.T) {
	ctx := context.Background()
	service, state, provider, accountID := commerceWavePlanFixture(t)
	state.subscription.CancelAtPeriodEnd = true
	preview, err := service.PreviewPlanChange(ctx, PreviewPlanChangeInput{AccountID: accountID, OfferKey: "starter_year"})
	if err != nil {
		t.Fatal(err)
	}
	state.updateChangeErr = errors.New("database unavailable")
	input := ConfirmPlanChangeInput{AccountID: accountID, OfferKey: "starter_year", QuoteFingerprint: preview.QuoteFingerprint, OperationKey: "operation-persistence-failure"}
	if _, err := service.ConfirmPlanChange(ctx, input); err == nil || len(provider.changeRequests) != 1 || len(provider.cancelKeys) != 0 || state.openChange.State != "scheduled" {
		t.Fatalf("provider success persistence error=%v change=%+v", err, state.openChange)
	}
	state.updateChangeErr = nil
	result, err := service.ConfirmPlanChange(ctx, input)
	if err != nil || !result.Pending || len(provider.changeRequests) != 1 {
		t.Fatalf("replay result=%+v error=%v calls=%d", result, err, len(provider.changeRequests))
	}
}

func TestCommercePlanChangeRequiresCancellationRestoreCapability(t *testing.T) {
	ctx := context.Background()
	service, state, provider, accountID := commerceWavePlanFixture(t)
	state.subscription.CancelAtPeriodEnd = true
	reactivationOnly := &commerceWaveReactivationOnlyProvider{commerceWavePlanProvider: commerceWavePlanProvider{checkoutProviderStub: checkoutProviderStub{name: "stripe"}, preview: provider.preview}}
	registry, err := NewProviderRegistry(ProviderFactoryContext{ProviderEnvironment: ProviderEnvironmentTest}, map[string]ProviderFactory{
		"stripe": func(context.Context, ProviderFactoryContext) (PaymentProvider, error) { return reactivationOnly, nil },
	})
	if err != nil {
		t.Fatal(err)
	}
	service.providers = registry
	preview, err := service.PreviewPlanChange(ctx, PreviewPlanChangeInput{AccountID: accountID, OfferKey: "starter_year"})
	if err != nil {
		t.Fatal(err)
	}
	_, err = service.ConfirmPlanChange(ctx, ConfirmPlanChangeInput{AccountID: accountID, OfferKey: "starter_year", QuoteFingerprint: preview.QuoteFingerprint, OperationKey: "no-restoration-capability"})
	if err == nil || reactivationOnly.called || state.openChange == nil || state.openChange.State != "failed" {
		t.Fatalf("unsafe reactivation: error=%v called=%v change=%+v", err, reactivationOnly.called, state.openChange)
	}
}

func TestCommerceBulkCancellationScheduledCancellationPortalsAndInvoiceLinks(t *testing.T) {
	ctx := context.Background()
	service, state, provider, accountID := commerceWavePlanFixture(t)
	state.subscriptions = []CommerceSubscription{
		{ID: "z", AccountID: accountID, Provider: "stripe", ProviderSubscriptionID: "sub-z", Status: "active"},
		{ID: "a", AccountID: accountID, Provider: "stripe", ProviderSubscriptionID: "sub-a", Status: "trialing"},
		{ID: "skip", AccountID: accountID, Provider: "stripe", ProviderSubscriptionID: "sub-skip", Status: "active", CancelAtPeriodEnd: true},
		{ID: "terminal", AccountID: accountID, Provider: "stripe", ProviderSubscriptionID: "sub-terminal", Status: "canceled"},
	}
	result, err := service.CancelAllSubscriptions(ctx, accountID, "wave6-cancel-all")
	if err != nil || result.CanceledCount != 2 || len(result.Subscriptions) != 2 || provider.cancelKeys[0] == "" || provider.cancelKeys[1] == "" {
		t.Fatalf("bulk cancellation = %+v, error = %v, keys = %v", result, err, provider.cancelKeys)
	}
	provider.cancelErr = errors.New("cancel failed")
	state.subscriptions = []CommerceSubscription{{ID: "one", AccountID: accountID, Provider: "stripe", ProviderSubscriptionID: "sub-one", Status: "active"}}
	failed, err := service.CancelAllSubscriptions(ctx, accountID, "wave6-cancel-failure")
	if err == nil || failed.CanceledCount != 0 || len(failed.Subscriptions) != 1 || failed.Subscriptions[0].Error == "" {
		t.Fatalf("bulk cancellation failure = %+v, error = %v", failed, err)
	}

	state.subscription = &CommerceSubscription{AccountID: accountID, Provider: "stripe", ProviderSubscriptionID: "sub-1", Status: "active"}
	state.openChange = &BillingSubscriptionChange{ID: "scheduled-1", State: "scheduled", Effective: "renewal", ProviderOperationID: "provider-op"}
	provider.cancelErr = nil
	if err := service.CancelScheduledPlanChange(ctx, accountID, "wave6-scheduled-cancel"); err != nil || len(provider.scheduledCalls) != 1 || state.openChange.State != "canceled" {
		t.Fatalf("scheduled cancellation = %v, calls = %v, change = %+v", err, provider.scheduledCalls, state.openChange)
	}
	state.openChange = &BillingSubscriptionChange{ID: "not-scheduled", State: "awaiting_payment", Effective: "immediate"}
	if err := service.CancelScheduledPlanChange(ctx, accountID, "wave6-not-scheduled"); err == nil {
		t.Fatal("non-scheduled change accepted for cancellation")
	}

	state.subscription = &CommerceSubscription{AccountID: accountID, Provider: "stripe", ProviderSubscriptionID: "sub-1", Status: "active"}
	state.openChange = nil
	if url, err := service.CreatePortalSession(ctx, PortalSessionInput{AccountID: accountID, Purpose: PortalPurposeBilling, ReturnURL: "https://app.example/return"}); err != nil || url != provider.portalURL {
		t.Fatalf("billing portal = %q, error = %v", url, err)
	}
	if url, err := service.CreatePortalSession(ctx, PortalSessionInput{AccountID: accountID, Purpose: PortalPurposePaymentMethod, ReturnURL: "https://app.example/return"}); err != nil || url != provider.updateURL {
		t.Fatalf("payment-method portal = %q, error = %v", url, err)
	}
	if url, err := service.CreatePortalSession(ctx, PortalSessionInput{AccountID: accountID, Purpose: PortalPurposeSubscription, ReturnURL: "https://app.example/return"}); err != nil || url != "https://subscription.example" || len(provider.subscriptionPortalArgs) != 3 || provider.subscriptionPortalArgs[0] != "cus-1" || provider.subscriptionPortalArgs[1] != "sub-1" || provider.subscriptionPortalArgs[2] != "https://app.example/return" {
		t.Fatalf("subscription portal = %q, error = %v, args = %v", url, err, provider.subscriptionPortalArgs)
	}
	state.subscription.Provider = "other"
	state.customers["other"] = &BillingCustomerRecord{Provider: "stripe", ProviderCustomerID: "cus-1", AccountID: accountID}
	if _, err := service.CreatePortalSession(ctx, PortalSessionInput{AccountID: accountID, Purpose: PortalPurposeSubscription, ReturnURL: "https://app.example/return"}); err == nil {
		t.Fatal("subscription portal with mismatched customer provider accepted")
	}
	state.subscription = nil
	if _, err := service.CreatePortalSession(ctx, PortalSessionInput{AccountID: accountID, Purpose: PortalPurposeSubscription, ReturnURL: "https://app.example/return"}); err == nil {
		t.Fatal("subscription portal without subscription accepted")
	}
	if url, err := service.CreatePortalSession(ctx, PortalSessionInput{AccountID: accountID, Purpose: PortalPurposePaymentMethod, ReturnURL: "https://app.example/return", CancelURL: "https://app.example/cancel"}); err != nil || url != provider.setupURL {
		t.Fatalf("payment setup portal = %q, error = %v", url, err)
	}
	if _, err := service.CreatePortalSession(ctx, PortalSessionInput{AccountID: accountID, Purpose: PortalPurpose("other"), ReturnURL: "https://app.example/return"}); err == nil {
		t.Fatal("invalid portal purpose accepted")
	}

	state.invoices = []BillingInvoice{{ProviderInvoiceID: "invoice-1", Provider: "stripe", AccountID: accountID, Status: "paid"}}
	if url, err := service.GetInvoiceLink(ctx, GetInvoiceLinkInput{AccountID: accountID, Document: InvoiceDocumentLocator{Kind: "provider_invoice", Provider: "stripe", ProviderDocumentID: "invoice-1"}}); err != nil || url != provider.invoiceURL {
		t.Fatalf("provider invoice link = %q, error = %v", url, err)
	}
	entry := &LedgerEntry{EntryID: "ledger-1", AccountID: accountID, Metadata: CreditMetadata{"provider": "stripe", "provider_invoice_id": "invoice-2"}}
	service.credits.store.(*commerceWaveCreditStore).entry = entry
	if _, err := service.GetInvoiceLink(ctx, GetInvoiceLinkInput{AccountID: accountID, Document: InvoiceDocumentLocator{Kind: "ledger_entry", LedgerEntryID: entry.EntryID}}); err == nil {
		t.Fatal("metadata-only invoice accepted")
	}
	state.invoices = append(state.invoices, BillingInvoice{ProviderInvoiceID: "invoice-2", Provider: "stripe", AccountID: accountID, Status: "paid"})
	if url, err := service.GetInvoiceLink(ctx, GetInvoiceLinkInput{AccountID: accountID, Document: InvoiceDocumentLocator{Kind: "ledger_entry", LedgerEntryID: entry.EntryID}}); err != nil || url != provider.invoiceURL {
		t.Fatalf("ledger invoice link = %q, error = %v", url, err)
	}
	if _, err := service.GetInvoiceLink(ctx, GetInvoiceLinkInput{AccountID: accountID, Document: InvoiceDocumentLocator{Kind: "provider_invoice", Provider: "stripe", ProviderDocumentID: "missing"}}); err == nil {
		t.Fatal("unknown provider invoice accepted")
	}
}

func TestCommercePortalAndPlanCapabilityErrors(t *testing.T) {
	ctx := context.Background()
	service, state, _, accountID := commerceWavePlanFixture(t)
	base := &commerceWavePaymentProvider{checkoutProviderStub: checkoutProviderStub{name: "stripe"}}
	service = newCommerceWaveService(t, state, service.credits.store.(*commerceWaveCreditStore), base, service.credits.store.(*commerceWaveCreditStore).active.Config)
	if _, err := service.CreatePortalSession(ctx, PortalSessionInput{AccountID: accountID, ReturnURL: "https://app.example/return"}); err == nil {
		t.Fatal("missing customer portal capability accepted")
	}
	if _, err := service.PreviewPlanChange(ctx, PreviewPlanChangeInput{AccountID: accountID, OfferKey: "starter_year"}); err == nil {
		t.Fatal("missing plan preview capability accepted")
	}
}

func TestCommerceAutoRechargeRetryAndPersistedProviderSelection(t *testing.T) {
	ctx := context.Background()
	store := &autoRechargeStoreStub{topup: &AutoRechargeTopup{ID: "topup-1"}, customer: &AutoRechargeCustomer{UserID: "user-1", Provider: "stripe", ProviderCustomerID: "cus-1"}, profile: autoRechargeActiveProfile()}
	store.profile.State = AutoRechargeStatePaused
	store.profile.Armed = false
	provider := &autoRechargeProviderStub{autoRechargeProviderBase: autoRechargeProviderBase{name: "stripe"}, methods: []PaymentMethodInfo{{ID: "pm-1", Last4: "4242", Brand: "visa", ExpiryMonth: 1, ExpiryYear: 2030, IsDefault: true}}, charge: SavedPaymentChargeResult{ProviderPaymentID: "payment-1", Status: SavedPaymentChargeProcessing}}
	autoService := autoRechargeTestService(t, store, "wave6-retry")
	credits := &commerceWaveCreditStore{balance: BalanceResult{UserID: "user-1", Balance: MustAmount("1")}}
	state := &commerceWaveState{}
	service := newCommerceWaveService(t, state, credits, provider, checkoutTestConfig(t))
	service.AutoRecharge = &CommerceAutoRecharge{commerce: service, service: autoService}
	result, err := service.AutoRecharge.Retry(ctx, AutoRechargeInput{AccountID: "user-1", ReturnURL: "https://app.example/return"})
	if err != nil || result.Outcome != AutoRechargeOutcomeSubmitted || len(provider.charges) != 1 || store.profile.State != AutoRechargeStateActive || !store.profile.Armed {
		t.Fatalf("auto-recharge retry = %+v, error = %v, charges = %v, profile = %+v", result, err, provider.charges, store.profile)
	}

	noProfile := &autoRechargeStoreStub{topup: &AutoRechargeTopup{ID: "topup-1"}, customer: &AutoRechargeCustomer{UserID: "user-2", Provider: "dodo", ProviderCustomerID: "cus-2"}}
	dodo := &autoRechargeProviderStub{autoRechargeProviderBase: autoRechargeProviderBase{name: "dodo"}}
	stripe := &autoRechargeProviderStub{autoRechargeProviderBase: autoRechargeProviderBase{name: "stripe"}}
	registry, err := NewProviderRegistry(ProviderFactoryContext{ProviderEnvironment: ProviderEnvironmentTest}, map[string]ProviderFactory{
		"dodo":   func(context.Context, ProviderFactoryContext) (PaymentProvider, error) { return dodo, nil },
		"stripe": func(context.Context, ProviderFactoryContext) (PaymentProvider, error) { return stripe, nil },
	})
	if err != nil {
		t.Fatal(err)
	}
	autoService = autoRechargeTestService(t, noProfile, "wave6-selection")
	selection := &CommerceService{providers: registry, state: &commerceWaveState{checkoutStoreStub: checkoutStoreStub{customers: map[string]*BillingCustomerRecord{"dodo": {Provider: "dodo", ProviderCustomerID: "cus-2", AccountID: "user-2"}}}}, catalog: &CatalogService{store: &commerceWaveCreditStore{active: &CatalogRevision{Config: checkoutTestConfig(t)}}}}
	selected, err := selection.autoRechargeProvider(ctx, "user-2", autoService)
	if err != nil || selected.Name() != "dodo" {
		t.Fatalf("persisted customer provider = %v, error = %v", selected, err)
	}
}

func TestCommerceAutoRechargeRetryProviderMismatchIsRejected(t *testing.T) {
	store := &autoRechargeStoreStub{topup: &AutoRechargeTopup{ID: "topup-1"}, profile: autoRechargeActiveProfile()}
	service := autoRechargeTestService(t, store, "wave6-mismatch")
	provider := &autoRechargeProviderStub{autoRechargeProviderBase: autoRechargeProviderBase{name: "dodo"}}
	if _, err := service.Retry(context.Background(), provider, AutoRechargeProcessInput{UserID: "user-1", Balance: MustAmount("0")}); err == nil || !strings.Contains(err.Error(), "provider") {
		t.Fatalf("provider mismatch error = %v", err)
	}
}

func TestPlanChangeOfferIdentityAndAvailability(t *testing.T) {
	ctx := context.Background()
	service, state, provider, accountID := commerceWavePlanFixture(t)
	config := service.credits.store.(*commerceWaveCreditStore).active.Config
	offers := config["commerce"].(map[string]any)["offers"].(map[string]any)
	target := offers["starter_year"].(map[string]any)
	target["billing_interval"] = map[string]any{"unit": "month", "count": 1}
	target["availability"] = map[string]any{"regions": []any{"IN"}}
	if _, err := service.PreviewPlanChange(ctx, PreviewPlanChangeInput{AccountID: accountID, OfferKey: "starter_year"}); err == nil {
		t.Fatal("missing region accepted")
	}
	region := "in"
	preview, err := service.PreviewPlanChange(ctx, PreviewPlanChangeInput{AccountID: accountID, OfferKey: "starter_year", Region: &region})
	if err != nil || preview.Classification != PlanChangeLateral {
		t.Fatalf("preview = %+v, %v", preview, err)
	}
	if _, err := service.ConfirmPlanChange(ctx, ConfirmPlanChangeInput{AccountID: accountID, OfferKey: "starter_year", Region: &region, QuoteFingerprint: preview.QuoteFingerprint, OperationKey: "lateral"}); err != nil {
		t.Fatal(err)
	}
	if state.createdChange == nil || state.createdChange.Region == nil || *state.createdChange.Region != region {
		t.Fatal("region was not persisted")
	}
	_ = provider
	state.subscription.OfferKey = ""
	if _, err := service.PreviewPlanChange(ctx, PreviewPlanChangeInput{AccountID: accountID, OfferKey: "starter_year", Region: &region}); err == nil {
		t.Fatal("unknown current offer accepted")
	}
}

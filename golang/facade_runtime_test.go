package bursar

import (
	"context"
	"strings"
	"testing"
	"time"
)

// facadeStoreStub embeds the broad production contract but implements only the
// read/lifecycle calls exercised by facade and runtime tests.
type facadeStoreStub struct {
	CreditStore
	environment ProviderEnvironment
	active      *CatalogRevision
	closed      bool
}

func (s *facadeStoreStub) ProviderEnvironment() ProviderEnvironment { return s.environment }

type tenantCreditStore struct {
	*facadeStoreStub
	tenant string
}

func (s *tenantCreditStore) TenantID() string { return s.tenant }

type tenantBillingStore struct {
	*facadeBillingStoreStub
	tenant string
}

func (s *tenantBillingStore) TenantID() string { return s.tenant }

func (s *facadeStoreStub) GetActiveCatalog(context.Context) (*CatalogRevision, error) {
	return s.active, nil
}

func (s *facadeStoreStub) Close() error {
	s.closed = true
	return nil
}

type facadeBillingStoreStub struct {
	environment ProviderEnvironment
	completed   bool
}

func (s *facadeBillingStoreStub) ProviderEnvironment() ProviderEnvironment { return s.environment }

func (*facadeBillingStoreStub) ClaimBillingEvent(context.Context, BillingEvent) (BillingEventClaim, error) {
	return BillingEventClaim{State: BillingEventClaimed, ClaimToken: "claim-1"}, nil
}

func (s *facadeBillingStoreStub) CompleteBillingEvent(context.Context, string, string, string) (bool, error) {
	s.completed = true
	return true, nil
}

func (*facadeBillingStoreStub) FailBillingEvent(context.Context, string, string, string, string) (bool, error) {
	return true, nil
}

func TestBursarFacadeRejectsMismatchedProviderEnvironments(t *testing.T) {
	creditStore := &facadeStoreStub{environment: ProviderEnvironmentTest}
	billingStore := &facadeBillingStoreStub{environment: ProviderEnvironmentLive}
	_, err := New(Options{CreditStore: creditStore, BillingStore: billingStore})
	if err == nil {
		t.Fatal("New() accepted mismatched provider environments")
	}
	classified, ok := AsBursarError(err)
	if !ok || classified.Code != ErrorCodeConfig {
		t.Fatalf("New() error = %#v, want CONFIG_ERROR", err)
	}
}

func TestBursarFacadeValidatesTenantIdentityWhenAvailable(t *testing.T) {
	const tenant = "abcdefab-cdef-abcd-efab-cdefabcdefab"
	credit := &tenantCreditStore{&facadeStoreStub{environment: ProviderEnvironmentTest}, tenant}
	billing := &tenantBillingStore{&facadeBillingStoreStub{environment: ProviderEnvironmentTest}, " " + strings.ToUpper(tenant) + " "}
	if _, err := New(Options{CreditStore: credit, BillingStore: billing}); err != nil {
		t.Fatalf("equivalent normalized tenant IDs rejected: %v", err)
	}
	billing.tenant = "00000000-0000-0000-0000-000000000001"
	if _, err := New(Options{CreditStore: credit, BillingStore: billing}); err == nil {
		t.Fatal("accepted mismatched tenant IDs")
	} else if classified, ok := AsBursarError(err); !ok || classified.Code != ErrorCodeConfig {
		t.Fatalf("mismatch error = %#v, want CONFIG_ERROR", err)
	}
	billing.tenant = "invalid"
	if _, err := New(Options{CreditStore: credit, BillingStore: billing}); err == nil {
		t.Fatal("accepted invalid tenant ID")
	}
	if _, err := New(Options{CreditStore: credit, BillingStore: &facadeBillingStoreStub{environment: ProviderEnvironmentTest}}); err != nil {
		t.Fatalf("custom store without tenant introspection rejected: %v", err)
	}
}

func TestBursarConstructorValidatesRequiredOptions(t *testing.T) {
	if sdk, err := New(Options{}); sdk != nil || err == nil {
		t.Fatalf("New(Options{}) = sdk:%v error:%v, want typed error", sdk, err)
	}
	store := &facadeStoreStub{environment: ProviderEnvironmentTest}
	if sdk, err := New(Options{CreditStore: store, BillingOptions: &BillingServiceOptions{}}); sdk != nil || err == nil {
		t.Fatalf("billing options without store = sdk:%v error:%v, want typed error", sdk, err)
	}
	emitter := NewCreditEventEmitter()
	if sdk, err := New(Options{CreditStore: store, BillingStore: &facadeBillingStoreStub{environment: "invalid"}}); sdk != nil || err == nil {
		t.Fatalf("invalid billing environment = sdk:%v error:%v, want typed error", sdk, err)
	}
	sdk, err := New(Options{CreditStore: store, CreditsOptions: CreditsServiceOptions{EventSink: emitter}})
	if err != nil || sdk == nil || sdk.Credits.events != emitter {
		t.Fatalf("valid emitter = sdk:%v error:%v, want emitter snapshot", sdk, err)
	}
	if err := sdk.Close(); err != nil {
		t.Fatalf("emitter facade Close() error = %v", err)
	}
	if sdk, err := New(Options{CreditStore: store, BillingStore: &facadeBillingStoreStub{environment: ProviderEnvironmentTest}}); err != nil || sdk == nil || sdk.Billing == nil {
		t.Fatalf("billing without options = sdk:%v error:%v, want billing capability", sdk, err)
	}
}

func TestBursarAppliesBillingOptionsAcrossHandlerSurfaces(t *testing.T) {
	creditStore := &facadeStoreStub{environment: ProviderEnvironmentTest}
	billingStore := &facadeBillingStoreStub{environment: ProviderEnvironmentTest}
	grace := time.Hour
	autoSelect := false
	sdk, err := New(Options{
		CreditStore:  creditStore,
		BillingStore: billingStore,
		BillingOptions: &BillingServiceOptions{
			Handlers: map[BillingEventType]BillingEventHandler{
				BillingEventPaymentSucceeded: func(context.Context, BillingEvent, string) error { return nil },
			},
			DefaultHandler: func(context.Context, BillingEvent, string) error { return nil },
			EventHandlers: map[BillingEventType]BillingEventCallback{
				BillingEventPaymentSucceeded: func(context.Context, BillingEvent, string) {},
			},
			AutoSelectEntitlementSource: &autoSelect,
			PastDueGracePeriod:          &grace,
		},
	})
	if err != nil {
		t.Fatalf("New() error = %v", err)
	}
	if sdk.Billing == nil || sdk.Billing.defaultHandler == nil || sdk.Billing.provisioning != sdk.Credits || sdk.Billing.autoSelectEntitlementSource || sdk.Billing.pastDueGracePeriod != grace {
		t.Fatalf("billing options were not applied: %#v", sdk.Billing)
	}
	if len(sdk.Billing.handlers) != 1 || len(sdk.Billing.eventHandlers) != 1 {
		t.Fatalf("billing handler maps = handlers:%d events:%d", len(sdk.Billing.handlers), len(sdk.Billing.eventHandlers))
	}
	if err := sdk.Close(); err != nil {
		t.Fatalf("Bursar.Close() error = %v", err)
	}
}

func TestBursarRejectsNegativeBillingGracePeriod(t *testing.T) {
	grace := -time.Second
	_, err := New(Options{
		CreditStore:  &facadeStoreStub{environment: ProviderEnvironmentTest},
		BillingStore: &facadeBillingStoreStub{environment: ProviderEnvironmentTest},
		BillingOptions: &BillingServiceOptions{
			PastDueGracePeriod: &grace,
		},
	})
	if err == nil {
		t.Fatal("negative billing grace period was accepted")
	}
}

func TestBursarComposesCommerceStoreCapabilities(t *testing.T) {
	store := &billingManagementStore{
		billingLifecycleStoreStub: &billingLifecycleStoreStub{environment: ProviderEnvironmentTest},
		checkoutStoreStub:         &checkoutStoreStub{},
		autoRechargeStoreStub:     &autoRechargeStoreStub{},
		activeCatalog:             &CatalogRevision{Config: map[string]any{"version": 1}},
	}
	sdk, err := New(Options{
		CreditStore:  &facadeStoreStub{environment: ProviderEnvironmentTest},
		BillingStore: store,
		CommerceOptions: &CommerceOptions{
			Providers: &ProviderRegistry{context: ProviderFactoryContext{ProviderEnvironment: ProviderEnvironmentTest}},
		},
	})
	if err != nil {
		t.Fatalf("New() commerce error = %v", err)
	}
	if sdk.Commerce == nil || sdk.Billing == nil || sdk.Billing.AutoRecharge == nil {
		t.Fatalf("composed capabilities = billing:%v autoRecharge:%v commerce:%v", sdk.Billing != nil, sdk.Billing != nil && sdk.Billing.AutoRecharge != nil, sdk.Commerce != nil)
	}
	if err := sdk.Close(); err != nil {
		t.Fatalf("commerce facade Close() error = %v", err)
	}
}

func TestBursarFacadeOwnsBillingIngestion(t *testing.T) {
	creditStore := &facadeStoreStub{environment: ProviderEnvironmentTest}
	billingStore := &facadeBillingStoreStub{environment: ProviderEnvironmentTest}
	sdk, err := New(Options{
		CreditStore:  creditStore,
		BillingStore: billingStore,
		BillingOptions: &BillingServiceOptions{DefaultHandler: func(context.Context, BillingEvent, string) error {
			return nil
		}},
	})
	if err != nil {
		t.Fatalf("New() error = %v", err)
	}
	if !sdk.Billing.HasProvisioning() {
		t.Fatal("facade billing did not receive the shared CreditsService provisioning port")
	}
	result, err := sdk.IngestBillingEvent(context.Background(), BillingEvent{
		EventID:    "event-1",
		Provider:   "stripe",
		Type:       BillingEventPaymentSucceeded,
		OccurredAt: time.Now().UTC(),
		Payment:    &BillingPayment{ProviderPaymentID: "pay-1", Provider: "stripe", Purpose: "subscription", Status: "succeeded", Currency: "USD"},
	})
	if err != nil {
		t.Fatalf("IngestBillingEvent() error = %v", err)
	}
	if !result.Handled || !billingStore.completed {
		t.Fatalf("billing result = %#v, completed = %v; want completed event", result, billingStore.completed)
	}
}

func TestFacadeRejectsConflictingStoreBindings(t *testing.T) {
	const tenant = "abcdefff-1111-4111-8111-111111111111"
	current := &PostgresStore{tenantID: tenant, providerEnvironment: ProviderEnvironmentTest}
	foreign := &PostgresStore{tenantID: "22222222-2222-4222-8222-222222222222", providerEnvironment: ProviderEnvironmentTest}
	live := &PostgresStore{tenantID: tenant, providerEnvironment: ProviderEnvironmentLive}
	providers := commerceBoundaryRegistry(t, map[string]*checkoutProviderStub{"test": {name: "test"}})

	for name, options := range map[string]Options{
		"typed nil credit store":     {CreditStore: (*facadeStoreStub)(nil)},
		"typed nil billing store":    {CreditStore: current, BillingStore: (*facadeBillingStoreStub)(nil)},
		"invalid credit tenant":      {CreditStore: &tenantCreditStore{&facadeStoreStub{environment: ProviderEnvironmentTest}, "invalid"}},
		"invalid credit environment": {CreditStore: &facadeStoreStub{environment: "invalid"}},
		"analytics":                  {CreditStore: current, CreditsOptions: CreditsServiceOptions{Analytics: foreign}},
		"usage":                      {CreditStore: current, CreditsOptions: CreditsServiceOptions{UsageStore: foreign}},
		"provisioning override":      {CreditStore: current, BillingStore: current, BillingOptions: &BillingServiceOptions{Provisioning: foreign}},
		"checkout":                   {CreditStore: current, BillingStore: current, CommerceOptions: &CommerceOptions{Providers: providers, Store: foreign}},
		"state":                      {CreditStore: current, BillingStore: current, CommerceOptions: &CommerceOptions{Providers: providers, StateStore: foreign}},
		"recharge":                   {CreditStore: current, BillingStore: current, CommerceOptions: &CommerceOptions{Providers: providers, AutoRechargeStore: foreign}},
		"recharge environment":       {CreditStore: current, BillingStore: current, CommerceOptions: &CommerceOptions{Providers: providers, AutoRechargeStore: live}},
	} {
		t.Run(name, func(t *testing.T) {
			if sdk, err := New(options); err == nil || sdk != nil {
				t.Fatalf("unexpected construction success: sdk=%v err=%v", sdk, err)
			} else if typed, ok := AsBursarError(err); !ok || typed.Code != ErrorCodeConfig {
				t.Fatalf("expected typed configuration error, got %v", err)
			}
		})
	}
}

func TestFacadeScopesReusableRegistryWithoutSharingProviderCache(t *testing.T) {
	var resolved []string
	factories := map[string]ProviderFactory{
		"stub": func(_ context.Context, ctx ProviderFactoryContext) (PaymentProvider, error) {
			resolved = append(resolved, ctx.TenantID)
			return &providerStub{name: "stub"}, nil
		},
	}
	providers, err := NewProviderRegistry(ProviderFactoryContext{ProviderEnvironment: ProviderEnvironmentTest}, factories)
	if err != nil {
		t.Fatal(err)
	}
	for index, tenant := range []string{"abcdefff-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"} {
		store := &PostgresStore{tenantID: tenant, providerEnvironment: ProviderEnvironmentTest}
		bound, err := New(Options{CreditStore: store, BillingStore: store, CommerceOptions: &CommerceOptions{Providers: providers}})
		if err != nil {
			t.Fatal(err)
		}
		for range 2 {
			if _, err := bound.Commerce.providers.Get(t.Context(), "stub"); err != nil {
				t.Fatal(err)
			}
		}
		if bound.TenantID() != tenant || len(resolved) != index+1 || resolved[index] != tenant {
			t.Fatalf("tenant=%s factory scopes=%v", bound.TenantID(), resolved)
		}
		if err := bound.Close(); err != nil {
			t.Fatal(err)
		}
	}
	if providers.context.TenantID != "" {
		t.Fatal("shared registry was rebound to a single tenant")
	}
}

func TestFacadeSupportsCreditStoresWithoutProvisioning(t *testing.T) {
	sdk, err := New(Options{CreditStore: &facadeStoreStub{environment: ProviderEnvironmentTest}})
	if err != nil {
		t.Fatal(err)
	}
	_, err = sdk.Accounts.OnAccountCreated(t.Context(), AccountCreatedInput{AccountID: "user", EventKey: "signup"})
	if typed, ok := AsBursarError(err); !ok || typed.Code != ErrorCodeCapabilityNotSupported {
		t.Fatalf("provisioning error = %v", err)
	}
}

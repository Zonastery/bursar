// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package bursar

import (
	"context"
	"reflect"
)

// Options constructs Bursar's single application-facing facade. CreditStore
// is always required. Billing and commerce are optional capabilities, but
// commerce requires billing and a durable checkout-intent store.
type Options struct {
	CreditStore     CreditStore
	CreditsOptions  CreditsServiceOptions
	BillingStore    BillingStore
	BillingOptions  *BillingServiceOptions
	CommerceOptions *CommerceOptions
}

// Bursar groups a tenant's catalog, credits, account lifecycle, billing, and
// optional commerce capabilities. Applications should construct this facade
// once per tenant-bound store instead of wiring unrelated service instances.
type Bursar struct {
	Credits  *CreditsService
	Catalog  *CatalogService
	Accounts *AccountService
	Billing  *BillingService
	Commerce *CommerceService
	tenantID string
}

// New constructs the application-facing Bursar facade.
func New(options Options) (*Bursar, error) {
	if options.BillingStore == nil && (options.BillingOptions != nil || options.CommerceOptions != nil) {
		return nil, newConfigError("billing and commerce options require a billing store", nil)
	}
	credits, err := NewCreditsService(options.CreditStore, options.CreditsOptions)
	if err != nil {
		return nil, err
	}
	accounts, _ := options.CreditStore.(AccountProvisioningStore)
	sdk := &Bursar{
		Credits:  credits,
		Catalog:  credits.Catalog(),
		Accounts: &AccountService{store: accounts},
		tenantID: credits.scope.TenantID,
	}
	if options.BillingStore == nil {
		return sdk, nil
	}

	var billingOptions BillingServiceOptions
	if options.BillingOptions != nil {
		billingOptions = *options.BillingOptions
		if billingOptions.Provisioning != nil {
			return nil, newConfigError("Bursar owns billing provisioning through its credit store", nil)
		}
	}
	billingOptions.Provisioning = credits
	sdk.Billing, err = NewBillingService(options.BillingStore, billingOptions)
	if err != nil {
		return nil, err
	}
	sdk.tenantID = sdk.Billing.scope.TenantID
	if options.CommerceOptions == nil {
		if store, ok := options.BillingStore.(AutoRechargeStore); ok {
			sdk.Billing.AutoRecharge, err = NewAutoRechargeService(sdk.Catalog, store, AutoRechargeServiceOptions{})
			if err != nil {
				return nil, err
			}
		}
		return sdk, nil
	}

	sdk.Commerce, err = NewCommerceService(sdk.Billing, sdk.Catalog, credits, *options.CommerceOptions)
	if err != nil {
		return nil, err
	}
	providers := sdk.Commerce.providers
	sdk.tenantID = providers.context.TenantID
	sdk.Catalog.storefrontEnvironment = providers.Environment()
	sdk.Catalog.storefrontProviders = providers.Configured()
	sdk.Catalog.storefrontProvidersConfigured = true
	return sdk, nil
}

// TenantID returns the canonical tenant UUID, or an empty string for custom
// stores that expose no tenant binding.
func (b *Bursar) TenantID() string {
	if b == nil {
		return ""
	}
	return b.tenantID
}

// RequireBilling returns billing or a typed capability error.
func (b *Bursar) RequireBilling() (*BillingService, error) {
	if b == nil || b.Billing == nil {
		return nil, NewError("Bursar billing capability is not configured", ErrorOptions{Code: ErrorCodeCapabilityNotConfigured, Category: ErrorCategoryInvalidRequest})
	}
	return b.Billing, nil
}

// RequireCommerce returns commerce or a typed capability error.
func (b *Bursar) RequireCommerce() (*CommerceService, error) {
	if b == nil || b.Commerce == nil {
		return nil, NewError("Bursar commerce capability is not configured", ErrorOptions{Code: ErrorCodeCommerceNotConfigured, Category: ErrorCategoryInvalidRequest})
	}
	return b.Commerce, nil
}

// IngestBillingEvent feeds a previously verified, normalized provider event
// through facade-owned billing event claiming and completion.
func (b *Bursar) IngestBillingEvent(ctx context.Context, event BillingEvent) (BillingEventResult, error) {
	billing, err := b.RequireBilling()
	if err != nil {
		return BillingEventResult{}, err
	}
	return billing.Ingest(ctx, event)
}

// Close releases credit-store resources. Billing stores that own separate
// resources should expose and close their own lifecycle in application setup.
func (b *Bursar) Close() error {
	if b == nil {
		return nil
	}
	if b.Commerce != nil {
		b.Commerce.Close()
	}
	if b.Credits == nil {
		return nil
	}
	return b.Credits.Close()
}

type providerEnvironmentSource interface {
	ProviderEnvironment() ProviderEnvironment
}

type tenantIDSource interface {
	TenantID() string
}

// resolveScope validates every advertised binding before composing independently
// supplied stores or providers. Custom stores can omit either capability.
func resolveScope(scope ProviderFactoryContext, sources ...any) (ProviderFactoryContext, error) {
	for _, source := range sources {
		if source == nil {
			continue
		}
		if isNilDependency(source) {
			return scope, newConfigError("configured dependency must not be nil", nil)
		}
		if bound, ok := source.(tenantIDSource); ok {
			id, err := normalizeTenantID(bound.TenantID())
			if err != nil {
				return scope, err
			}
			if scope.TenantID != "" && scope.TenantID != id {
				return scope, newConfigError("Bursar tenant IDs must match", nil)
			}
			scope.TenantID = id
		}
		if bound, ok := source.(providerEnvironmentSource); ok {
			environment := bound.ProviderEnvironment()
			if err := environment.Validate(); err != nil {
				return scope, newConfigError("invalid provider environment", err)
			}
			if scope.ProviderEnvironment != "" && scope.ProviderEnvironment != environment {
				return scope, newConfigError("Bursar provider environments must match", nil)
			}
			scope.ProviderEnvironment = environment
		}
	}
	return scope, nil
}

// An interface holding a nil pointer is non-nil. Check it at the boundary
// before calling metadata methods on third-party implementations.
func isNilDependency(dependency any) bool {
	value := reflect.ValueOf(dependency)
	switch value.Kind() {
	case reflect.Invalid:
		return true
	case reflect.Chan, reflect.Func, reflect.Interface, reflect.Map, reflect.Pointer, reflect.Slice:
		return value.IsNil()
	default:
		return false
	}
}

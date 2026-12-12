// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package bursar

import (
	"context"
	"sync"
	"time"
)

const defaultCatalogCacheTTL = 5 * time.Minute

// CatalogStore supplies the revisions and assignments needed to price usage,
// including historical prices for in-flight leases and pinned plans.
type CatalogStore interface {
	GetLeasePricingContext(ctx context.Context, userID, leaseID string) (*LeasePricingContext, error)
	GetActiveCatalog(ctx context.Context) (*CatalogRevision, error)
	PublishAndActivateCatalog(ctx context.Context, config map[string]any, label string, rollout CatalogRollout) (string, error)
	GetCatalogHistory(ctx context.Context) ([]CatalogRevisionSummary, error)
	GetCatalogRevision(ctx context.Context, version int) (*CatalogRevision, error)
	ActivateCatalogRevision(ctx context.Context, version int, rollout CatalogRollout) (string, error)
	PublishCatalogDraft(ctx context.Context, config map[string]any, label string) (string, error)
	GetUserPlan(ctx context.Context, userID string) (GetUserPlanResult, error)
	SetPlanRevisionPin(ctx context.Context, userID string, pinned bool) (bool, error)
	ApplyDuePlanChanges(ctx context.Context, limit int) (int, error)
}

// CatalogServiceOptions controls automatic active-catalog refresh. A zero TTL
// disables automatic refresh; callers can still force a reload with Load.
type CatalogServiceOptions struct {
	CacheTTL time.Duration
}

// CatalogService owns process-local parsing and pricing-engine caching around
// the database-authoritative catalog revision. Catalog writes remain atomic
// database RPCs exposed through CatalogStore.
type CatalogService struct {
	store                         CatalogStore
	storefrontProviders           []string
	storefrontProvidersConfigured bool
	storefrontEnvironment         ProviderEnvironment

	mu             sync.RWMutex
	refreshMu      sync.Mutex
	activeID       string
	activeVersion  int
	engine         *PricingEngine
	versionEngines map[int]*PricingEngine
	cacheTTL       time.Duration
	loadedAt       time.Time
	now            func() time.Time
}

// NewCatalogService constructs the catalog capability for a durable store.
func NewCatalogService(store CatalogStore) (*CatalogService, error) {
	return NewCatalogServiceWithOptions(store, CatalogServiceOptions{CacheTTL: defaultCatalogCacheTTL})
}

// NewCatalogServiceWithOptions constructs a catalog capability with an
// explicit refresh TTL.
func NewCatalogServiceWithOptions(store CatalogStore, options CatalogServiceOptions) (*CatalogService, error) {
	if isNilDependency(store) {
		return nil, NewError("catalog store is required", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest})
	}
	if options.CacheTTL < 0 {
		return nil, NewError("catalog cache TTL must not be negative", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest})
	}
	service := &CatalogService{
		store: store, versionEngines: make(map[int]*PricingEngine),
		cacheTTL: options.CacheTTL, now: time.Now,
	}
	service.storefrontEnvironment = ProviderEnvironment(service.providerEnvironment())
	return service, nil
}

// GetActive returns the currently active persisted catalog revision, if any.
func (s *CatalogService) GetActive(ctx context.Context) (*CatalogRevision, error) {
	if s == nil || s.store == nil {
		return nil, NewError("catalog service is not initialized", ErrorOptions{Code: ErrorCodeStoreClosed, Category: ErrorCategoryUnavailable})
	}
	return s.store.GetActiveCatalog(ctx)
}

// GetHistory lists historical catalog revisions.
func (s *CatalogService) GetHistory(ctx context.Context) ([]CatalogRevisionSummary, error) {
	if s == nil || s.store == nil {
		return nil, NewError("catalog service is not initialized", ErrorOptions{Code: ErrorCodeStoreClosed, Category: ErrorCategoryUnavailable})
	}
	return s.store.GetCatalogHistory(ctx)
}

// GetRevision reads a historical catalog revision.
func (s *CatalogService) GetRevision(ctx context.Context, version int) (*CatalogRevision, error) {
	if s == nil || s.store == nil {
		return nil, NewError("catalog service is not initialized", ErrorOptions{Code: ErrorCodeStoreClosed, Category: ErrorCategoryUnavailable})
	}
	return s.store.GetCatalogRevision(ctx, version)
}

// IsLoaded reports whether this process currently has a parsed active catalog
// and pricing engine. It does not query PostgreSQL.
func (s *CatalogService) IsLoaded() bool {
	if s == nil {
		return false
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.engine != nil
}

// Load reads the current active persisted revision, validates it using the
// shared pricing schema and semantics, and installs an exact PricingEngine.
func (s *CatalogService) Load(ctx context.Context) error {
	if s == nil {
		return NewError("catalog service is not initialized", ErrorOptions{Code: ErrorCodeStoreClosed, Category: ErrorCategoryUnavailable})
	}
	s.refreshMu.Lock()
	defer s.refreshMu.Unlock()
	return s.refreshNow(ctx)
}

func (s *CatalogService) refreshNow(ctx context.Context) error {
	revision, err := s.GetActive(ctx)
	if err != nil {
		return err
	}
	if revision == nil {
		return NewError("no active Bursar catalog is available", ErrorOptions{Code: ErrorCodeCatalogNotLoaded, Category: ErrorCategoryNotFound})
	}
	s.mu.RLock()
	loaded := s.activeID == revision.ID && s.activeVersion == revision.Version && s.engine != nil
	s.mu.RUnlock()
	if loaded {
		s.mu.Lock()
		s.loadedAt = s.now().UTC()
		s.mu.Unlock()
		return nil
	}
	return s.install(revision)
}

// Refresh loads a cold or invalidated catalog and reloads once the TTL
// expires. A zero TTL disables time-based expiration only. Concurrent
// stale readers coalesce into one PostgreSQL read.
func (s *CatalogService) Refresh(ctx context.Context) error {
	if s == nil || s.store == nil {
		return NewError("catalog service is not initialized", ErrorOptions{Code: ErrorCodeStoreClosed, Category: ErrorCategoryUnavailable})
	}
	if !s.needsRefresh() {
		return nil
	}
	s.refreshMu.Lock()
	defer s.refreshMu.Unlock()
	if !s.needsRefresh() {
		return nil
	}
	return s.refreshNow(ctx)
}

func (s *CatalogService) needsRefresh() bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.loadedAt.IsZero() || (s.cacheTTL > 0 && s.now().Sub(s.loadedAt) >= s.cacheTTL)
}

// Invalidate marks the in-process catalog stale without discarding the last
// valid engine. The next TTL-aware Refresh or unpinned pricing call reloads it.
func (s *CatalogService) Invalidate() {
	if s != nil {
		s.invalidate(false)
	}
}

// A committed activation makes the previous engine unsafe even for callers
// reading Engine directly. A manual refresh request keeps it available.
func (s *CatalogService) invalidate(activated bool) {
	s.refreshMu.Lock()
	defer s.refreshMu.Unlock()
	s.mu.Lock()
	s.loadedAt = time.Time{}
	if activated {
		s.engine = nil
		s.activeID = ""
		s.activeVersion = 0
		clear(s.versionEngines)
	}
	s.mu.Unlock()
}

// GetConfig reads and validates the active persisted catalog. It does not
// require an explicit prior Load, which is useful for control-plane workflows.
func (s *CatalogService) GetConfig(ctx context.Context) (*BursarConfig, error) {
	revision, err := s.GetActive(ctx)
	if err != nil {
		return nil, err
	}
	if revision == nil {
		return nil, NewError("no active Bursar catalog is available", ErrorOptions{Code: ErrorCodeCatalogNotLoaded, Category: ErrorCategoryNotFound})
	}
	return LoadConfigFromMapWithEnvironment(revision.Config, s.providerEnvironment())
}

// PublicView projects the active catalog into a provider-safe product surface.
func (s *CatalogService) PublicView(ctx context.Context, options ...PublicCatalogOptions) (PublicCatalog, error) {
	if len(options) > 1 {
		return PublicCatalog{}, newConfigError("public view accepts at most one options value", nil)
	}
	config, err := s.GetConfig(ctx)
	if err != nil {
		return PublicCatalog{}, err
	}
	scope := PublicCatalogOptions{At: time.Now()}
	if len(options) > 0 {
		scope = options[0]
		if scope.At.IsZero() {
			scope.At = time.Now()
		}
	}
	return projectPublicCatalog(config, &scope, s.storefrontEnvironment, s.storefrontProviders, s.storefrontProvidersConfigured), nil
}

// Engine returns the current exact pricing engine after Load or Refresh.
func (s *CatalogService) Engine() (*PricingEngine, error) {
	if s == nil {
		return nil, NewError("catalog service is not initialized", ErrorOptions{Code: ErrorCodeCatalogNotLoaded, Category: ErrorCategoryUnavailable})
	}
	s.mu.RLock()
	engine := s.engine
	s.mu.RUnlock()
	if engine == nil {
		return nil, NewError("catalog is not loaded", ErrorOptions{Code: ErrorCodeCatalogNotLoaded, Category: ErrorCategoryConflict})
	}
	return engine, nil
}

// CalculateForUser prices metrics using the subject's effective catalog
// revision and rate card. A pinned assignment is always evaluated against its
// historical immutable revision rather than the process's active catalog.
func (s *CatalogService) CalculateForUser(ctx context.Context, userID string, metrics UsageMetrics) (CostBreakdown, error) {
	if s == nil || s.store == nil {
		return CostBreakdown{}, NewError("catalog service is not initialized", ErrorOptions{Code: ErrorCodeStoreClosed, Category: ErrorCategoryUnavailable})
	}
	breakdown, _, err := s.quoteForUser(ctx, userID, metrics)
	return breakdown, err
}

func (s *CatalogService) quoteForUser(ctx context.Context, userID string, metrics UsageMetrics) (CostBreakdown, *ExpectedPricing, error) {
	breakdown, expected, _, err := s.quoteForAdmission(ctx, userID, metrics)
	return breakdown, expected, err
}

// quoteForUserWithMetrics chooses metrics and prices them against the same
// captured plan and catalog. Flat jobs need the catalog to determine whether
// their operation declares the jobs measure.
func (s *CatalogService) quoteForUserWithMetrics(ctx context.Context, userID string, buildMetrics func(*PricingEngine) UsageMetrics) (UsageMetrics, CostBreakdown, *ExpectedPricing, error) {
	plan, err := s.store.GetUserPlan(ctx, userID)
	if err != nil {
		return UsageMetrics{}, CostBreakdown{}, nil, err
	}
	return s.quotePlanWithMetrics(ctx, plan, buildMetrics)
}

// Keep pricing and admission on the same plan snapshot, including on retry.
func (s *CatalogService) quoteForAdmission(ctx context.Context, userID string, metrics UsageMetrics) (CostBreakdown, *ExpectedPricing, *GetUserPlanResult, error) {
	plan, err := s.store.GetUserPlan(ctx, userID)
	if err != nil {
		return CostBreakdown{}, nil, nil, err
	}
	_, breakdown, expected, err := s.quotePlanWithMetrics(ctx, plan, func(*PricingEngine) UsageMetrics { return metrics })
	return breakdown, expected, &plan, err
}

func (s *CatalogService) quotePlanWithMetrics(ctx context.Context, plan GetUserPlanResult, buildMetrics func(*PricingEngine) UsageMetrics) (UsageMetrics, CostBreakdown, *ExpectedPricing, error) {
	var err error
	var engine *PricingEngine
	var version int
	if plan.CatalogVersion == nil {
		if err := s.Refresh(ctx); err != nil {
			return UsageMetrics{}, CostBreakdown{}, nil, err
		}
		// Read the active engine and its revision together; a concurrent refresh
		// must never pair an old price with a new revision number.
		s.mu.RLock()
		engine = s.engine
		version = s.activeVersion
		s.mu.RUnlock()
		if engine == nil || version == 0 {
			return UsageMetrics{}, CostBreakdown{}, nil, NewError("catalog is not loaded", ErrorOptions{Code: ErrorCodeCatalogNotLoaded, Category: ErrorCategoryNotFound})
		}
	} else {
		version = *plan.CatalogVersion
		engine, err = s.engineForVersion(ctx, version)
		if err != nil {
			return UsageMetrics{}, CostBreakdown{}, nil, err
		}
	}
	metrics := buildMetrics(engine)
	if err := validateRatedWire(metrics); err != nil {
		return UsageMetrics{}, CostBreakdown{}, nil, err
	}
	var breakdown CostBreakdown
	if plan.RateCard == "" {
		breakdown, err = engine.Calculate(metrics)
	} else {
		breakdown, err = engine.Calculate(metrics, PricingOptions{RateCard: plan.RateCard})
	}
	if err != nil {
		return UsageMetrics{}, CostBreakdown{}, nil, err
	}
	return metrics, breakdown, &ExpectedPricing{PlanID: plan.PlanID, CatalogVersion: version}, nil
}

// CalculateForLease prices settlement metrics from the catalog/plan snapshot
// captured when the lease was admitted. This prevents a mid-flight catalog or
// plan change from changing the final price.
func (s *CatalogService) CalculateForLease(ctx context.Context, userID, leaseID string, metrics UsageMetrics) (CostBreakdown, error) {
	if err := validateRatedWire(metrics); err != nil {
		return CostBreakdown{}, err
	}
	if s == nil || s.store == nil {
		return CostBreakdown{}, NewError("catalog service is not initialized", ErrorOptions{Code: ErrorCodeStoreClosed, Category: ErrorCategoryUnavailable})
	}
	pricingContext, err := s.store.GetLeasePricingContext(ctx, userID, leaseID)
	if err != nil {
		return CostBreakdown{}, err
	}
	if pricingContext == nil {
		return CostBreakdown{}, NewError("lease pricing context was not found", ErrorOptions{Code: ErrorCodeLeaseNotFound, Category: ErrorCategoryNotFound})
	}
	if pricingContext.OperationType != "" && metrics.Operation != pricingContext.OperationType {
		return CostBreakdown{}, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "usage operation must match reserved operation")
	}
	engine, err := s.engineForVersion(ctx, pricingContext.CatalogVersion)
	if err != nil {
		return CostBreakdown{}, err
	}
	rateCard := pricingContext.RateCard
	if rateCard == "" {
		rateCard, _ = engine.GetRateCardForPlan(pricingContext.PlanKey)
	}
	if rateCard == "" {
		return engine.Calculate(metrics)
	}
	return engine.Calculate(metrics, PricingOptions{RateCard: rateCard})
}

func (s *CatalogService) engineForVersion(ctx context.Context, version int) (*PricingEngine, error) {
	s.mu.RLock()
	engine := s.versionEngines[version]
	s.mu.RUnlock()
	if engine != nil {
		return engine, nil
	}
	revision, err := s.GetRevision(ctx, version)
	if err != nil {
		return nil, err
	}
	if revision == nil {
		return nil, NewError("catalog revision is unavailable for the pinned plan", ErrorOptions{
			Code:     ErrorCodeCatalogNotLoaded,
			Category: ErrorCategoryNotFound,
			Details:  map[string]any{"catalog_version": version},
		})
	}
	config, err := LoadConfigFromMapWithEnvironment(revision.Config, s.providerEnvironment())
	if err != nil {
		return nil, err
	}
	engine, err = NewPricingEngine(config)
	if err != nil {
		return nil, err
	}
	s.mu.Lock()
	if cached := s.versionEngines[version]; cached != nil {
		engine = cached
	} else {
		s.versionEngines[version] = engine
	}
	s.mu.Unlock()
	return engine, nil
}

// PublishDraft validates config before atomically creating an inactive catalog
// revision in the shared PostgreSQL contract.
func (s *CatalogService) PublishDraft(ctx context.Context, config map[string]any, label string) (string, error) {
	if s == nil || s.store == nil {
		return "", NewError("catalog service is not initialized", ErrorOptions{Code: ErrorCodeStoreClosed, Category: ErrorCategoryUnavailable})
	}
	parsed, err := LoadConfigFromMapWithEnvironment(config, s.providerEnvironment())
	if err != nil {
		return "", err
	}
	return s.store.PublishCatalogDraft(ctx, scopeScalarProviderBindings(CanonicalParsedBursarConfigDict(parsed), s.providerEnvironment()), label)
}

// Activate makes one existing revision active with the catalog-defined rollout
// policy, then invalidates the local cache.
func (s *CatalogService) Activate(ctx context.Context, version int, rollout CatalogRollout) (string, error) {
	if s == nil || s.store == nil {
		return "", NewError("catalog service is not initialized", ErrorOptions{Code: ErrorCodeStoreClosed, Category: ErrorCategoryUnavailable})
	}
	result, err := s.store.ActivateCatalogRevision(ctx, version, rollout)
	if err != nil {
		return result, err
	}
	// The activation is already durable at this point. Do not turn a cache
	// refresh failure into an apparent mutation failure: callers could retry a
	// successful activation and amplify side effects. Mark the cache stale so
	// the next read performs the refresh and reports any read failure there.
	s.invalidate(true)
	return result, nil
}

// PublishAndActivate validates and atomically publishes the next revision and
// rollout. It invalidates the cache only after a successful mutation.
func (s *CatalogService) PublishAndActivate(ctx context.Context, config map[string]any, label string, rollout CatalogRollout) (string, error) {
	if s == nil || s.store == nil {
		return "", NewError("catalog service is not initialized", ErrorOptions{Code: ErrorCodeStoreClosed, Category: ErrorCategoryUnavailable})
	}
	parsed, err := LoadConfigFromMapWithEnvironment(config, s.providerEnvironment())
	if err != nil {
		return "", err
	}
	result, err := s.store.PublishAndActivateCatalog(ctx, scopeScalarProviderBindings(CanonicalParsedBursarConfigDict(parsed), s.providerEnvironment()), label, rollout)
	if err != nil {
		return result, err
	}
	// Publishing and activation commit atomically in storage. Keep the mutation
	// result unambiguous and make the following read refresh the local cache.
	s.invalidate(true)
	return result, nil
}

// SetRevisionPin pins or unpins an existing subject assignment from automatic
// catalog rollout.
func (s *CatalogService) SetRevisionPin(ctx context.Context, userID string, pinned bool) (bool, error) {
	if s == nil || s.store == nil {
		return false, NewError("catalog service is not initialized", ErrorOptions{Code: ErrorCodeStoreClosed, Category: ErrorCategoryUnavailable})
	}
	return s.store.SetPlanRevisionPin(ctx, userID, pinned)
}

// ApplyDueChanges applies a bounded batch of renewal-effective plan changes.
func (s *CatalogService) ApplyDueChanges(ctx context.Context, limit int) (int, error) {
	if s == nil || s.store == nil {
		return 0, NewError("catalog service is not initialized", ErrorOptions{Code: ErrorCodeStoreClosed, Category: ErrorCategoryUnavailable})
	}
	limit, err := requireBoundedLimit(limit, defaultPageSize, maxMaintenanceBatchSize, "catalog change limit")
	if err != nil {
		return 0, err
	}
	return s.store.ApplyDuePlanChanges(ctx, limit)
}

func (s *CatalogService) install(revision *CatalogRevision) error {
	config, err := LoadConfigFromMapWithEnvironment(revision.Config, s.providerEnvironment())
	if err != nil {
		return err
	}
	engine, err := NewPricingEngine(config)
	if err != nil {
		return err
	}
	s.mu.Lock()
	s.activeID, s.activeVersion = revision.ID, revision.Version
	s.engine = engine
	s.versionEngines = map[int]*PricingEngine{revision.Version: engine}
	s.loadedAt = s.now().UTC()
	s.mu.Unlock()
	return nil
}

// providerEnvironment returns the store's bound namespace for publication.
func (s *CatalogService) providerEnvironment() string {
	if bound, ok := s.store.(providerEnvironmentSource); ok {
		return string(bound.ProviderEnvironment())
	}
	return ""
}

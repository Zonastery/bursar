// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

// Package runtime provides the Go SDK composition root for a tenant-scoped
// Bursar process. It wires the existing PostgreSQL authority to optional
// projections and the durable outbox without owning migrations or CLI state.
package runtime

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"strings"
	"sync"
	"time"

	bursar "github.com/Zonastery/bursar/golang/v3"
	"github.com/Zonastery/bursar/golang/v3/storage/clickhouse"
	"github.com/Zonastery/bursar/golang/v3/storage/s3"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"
)

var tenantSlugPattern = regexp.MustCompile(`^[a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?$`)
var diagnosticCodePattern = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9_.-]{0,127}$`)

// Component participates in startup and shutdown. Runtime closes only components it creates.
type Component interface {
	Start(context.Context) error
	Flush(context.Context) error
	Close(context.Context) error
}

// HealthChecker provides an optional active dependency probe.
type HealthChecker interface {
	Health(context.Context) error
}

// UsageStore keeps projection writes and both read paths on the same tenant.
type UsageStore interface {
	bursar.UsageEventSink
	bursar.UsageAnalyticsStore
	bursar.UsageChargeStore
	TenantID() string
}

// Options configures a complete tenant runtime. The primary connection is
// used for all financial and tenant-scoped operations. The operator
// connection is deliberately separate and unscoped.
type Options struct {
	TenantID            string
	TenantSlug          string
	ProviderEnvironment bursar.ProviderEnvironment
	DatabaseURL         string
	Pool                *pgxpool.Pool
	OperatorDatabaseURL string
	OperatorPool        *pgxpool.Pool
	Postgres            bursar.PostgresStoreOptions
	Operator            bursar.PostgresClientOptions
	CreditsOptions      bursar.CreditsServiceOptions
	BillingOptions      *bursar.BillingServiceOptions
	CommerceOptions     *bursar.CommerceOptions
	UsageSink           UsageStore
	ClickHouse          *clickhouse.Options
	BillingArchive      bursar.BillingPayloadArchive
	S3                  *s3.Options
	Outbox              *bursar.OutboxWorkerOptions
	DisableOutbox       bool
	Dependencies        *Dependencies
}

// Dependencies permits deterministic composition tests and applications that
// already own a facade. Supplied components and the facade are borrowed: they
// may be started or flushed but are never closed by Runtime. If a later
// borrowed component fails to start, its owner remains responsible for final
// shutdown.
type Dependencies struct {
	Bursar   *bursar.Bursar
	Recovery bursar.OutboxRecoveryStore

	Maintenance         *bursar.BursarMaintenance
	OperatorMaintenance *bursar.BursarOperatorMaintenance
	Worker              *bursar.OutboxWorker
	Components          []Component
}

// StartOptions controls catalog loading and its bounded retry policy. A nil
// LoadCatalog means true. A nil Retry uses Bursar's standard retry defaults.
type StartOptions struct {
	LoadCatalog *bool
	Retry       *bursar.BursarRetryOptions
}

// RuntimeHealth is a safe readiness snapshot with no credentials or SQL.
type RuntimeHealth struct {
	Ready           bool
	FinancialReady  bool
	ProjectionReady bool
	Degraded        bool
	Started         bool
	Closed          bool
	CatalogLoaded   bool
}

// RuntimeState records lifecycle state and the configured dependency count.
type RuntimeState struct {
	Started       bool
	Closed        bool
	CatalogLoaded bool
	Components    int

	Worker bursar.OutboxWorkerSnapshot
}

// DependencyStatus is the outcome of an explicit dependency check.
type DependencyStatus string

const (
	DependencyOK          DependencyStatus = "ok"
	DependencyError       DependencyStatus = "error"
	DependencySkipped     DependencyStatus = "skipped"
	DependencyUnsupported DependencyStatus = "unsupported"
)

// DependencyCheck is one best-effort readiness check. Health and State never
// populate this type because they intentionally do not perform I/O.
type DependencyCheck struct {
	Name    string
	OK      bool
	Latency time.Duration
	Error   string
	Skipped bool
	Status  DependencyStatus
	Reason  string
}

type CatalogDependencyCheck struct {
	DependencyCheck
	Loaded            bool
	CurrentRevisionID string
	CurrentRevision   int
}

type OutboxDependencyCheck struct {
	DependencyCheck
	Snapshot *bursar.OutboxStats
	Limit    int
}

// Diagnostics combines state with dependency outcomes.
type Diagnostics struct {
	CheckedAt       time.Time
	Health          RuntimeHealth
	Ready           bool
	FinancialReady  bool
	ProjectionReady bool
	Degraded        bool
	State           RuntimeState
	Postgres        DependencyCheck
	Catalog         CatalogDependencyCheck
	Outbox          OutboxDependencyCheck
	Components      []DependencyCheck
}

type runtimeComponent struct {
	component Component
	owned     bool
}

// Runtime owns the SDK-created stores, adapters, handlers, and worker. Caller
// supplied pools are borrowed by the underlying Postgres clients and remain
// open after Close.
type Runtime struct {
	Bursar         *bursar.Bursar
	PrimaryStore   *bursar.PostgresStore
	OperatorClient *bursar.PostgresClient
	tenantOperator *bursar.PostgresClient
	// Recovery is nil when no operator connection or recovery store is configured.
	Recovery bursar.OutboxRecoveryStore

	Maintenance         *bursar.BursarMaintenance
	OperatorMaintenance *bursar.BursarOperatorMaintenance
	Worker              *bursar.OutboxWorker
	UsageSink           UsageStore
	BillingArchive      bursar.BillingPayloadArchive

	components  []runtimeComponent
	mu          sync.Mutex
	lifecycleMu sync.Mutex
	started     bool
	closed      bool
	closeErr    error
	startErr    error
	ownsBursar  bool
	tenantID    string
	tenantSlug  string
}

// New composes the complete runtime from database URLs or
// caller-owned pools. Dependencies mode is intended for deterministic tests
// and advanced hosts that construct their own facade.
func New(ctx context.Context, options Options) (*Runtime, error) {
	if ctx == nil {
		return nil, errors.New("runtime context is required")
	}
	if options.Dependencies != nil {
		return newDependencyRuntime(options)
	}
	tenantID, tenantSlug, environment, err := normalizeOptions(&options)
	if err != nil {
		return nil, err
	}
	usageSink, archive, projectionComponents, err := prepareProjectionPorts(options, tenantID)
	if err != nil {
		return nil, err
	}
	r := &Runtime{
		UsageSink: usageSink, BillingArchive: archive, components: projectionComponents,
		tenantID: tenantID, tenantSlug: tenantSlug, ownsBursar: true,
	}
	if err := r.configure(ctx, options, environment); err != nil {
		return nil, errors.Join(err, r.Close(context.Background()))
	}
	return r, nil
}

// Register owned resources on the runtime as they are created. A partial
// setup follows the same shutdown path as a fully initialized instance.
func (r *Runtime) configure(ctx context.Context, options Options, environment bursar.ProviderEnvironment) error {
	primary := options.Postgres
	primary.TenantID = r.tenantID
	primary.ProviderEnvironment = environment
	primary.Pool = options.Pool
	primary.UsageBackend = "postgres"
	primary.BillingPayloadBackend = "postgres"
	if r.UsageSink != nil {
		primary.UsageBackend = "clickhouse"
	}
	if r.BillingArchive != nil {
		primary.BillingPayloadBackend = "s3"
	}
	var err error
	r.PrimaryStore, err = bursar.NewPostgresStore(ctx, strings.TrimSpace(options.DatabaseURL), primary)
	if err != nil {
		return fmt.Errorf("create primary PostgreSQL store: %w", err)
	}

	credits := options.CreditsOptions
	if r.UsageSink != nil {
		guarded := guardedUsage{store: r.PrimaryStore, target: r.UsageSink}
		credits.Analytics = guarded
		credits.UsageStore = guarded
	}
	r.Bursar, err = bursar.New(bursar.Options{
		CreditStore: r.PrimaryStore, CreditsOptions: credits, BillingStore: r.PrimaryStore,
		BillingOptions: options.BillingOptions, CommerceOptions: options.CommerceOptions,
	})
	if err != nil {
		return fmt.Errorf("create Bursar facade: %w", err)
	}
	r.Maintenance, err = newMaintenance(r.PrimaryStore, r.Bursar)
	if err != nil {
		return fmt.Errorf("create maintenance: %w", err)
	}
	if strings.TrimSpace(options.OperatorDatabaseURL) == "" && options.OperatorPool == nil {
		return nil
	}
	operator := options.Operator
	operator.TenantID = ""
	operator.AccessRole = bursar.PostgresAccessRoleOperator
	operator.ProviderEnvironment = environment
	operator.UsageBackend = primary.UsageBackend
	operator.BillingPayloadBackend = primary.BillingPayloadBackend
	r.OperatorClient, err = newOperatorClient(ctx, strings.TrimSpace(options.OperatorDatabaseURL), options.OperatorPool, operator)
	if err != nil {
		return fmt.Errorf("create operator PostgreSQL client: %w", err)
	}
	r.tenantOperator, err = r.OperatorClient.ForTenant(r.tenantID)
	if err != nil {
		return fmt.Errorf("create tenant operator PostgreSQL client: %w", err)
	}
	repository, err := bursar.NewPostgresStorageRepository(r.tenantOperator)
	if err != nil {
		return fmt.Errorf("create storage repository: %w", err)
	}
	r.Recovery = repository
	r.OperatorMaintenance, err = bursar.NewBursarOperatorMaintenance(r.OperatorClient)
	if err != nil {
		return fmt.Errorf("create operator maintenance: %w", err)
	}
	return r.addProjectionWorker(options, repository)
}

// TenantID returns the validated tenant UUID bound to this runtime.
func (r *Runtime) TenantID() string {
	if r == nil {
		return ""
	}
	return r.tenantID
}

// TenantSlug returns the optional normalized tenant slug.
func (r *Runtime) TenantSlug() string {
	if r == nil {
		return ""
	}
	return r.tenantSlug
}

func newDependencyRuntime(options Options) (*Runtime, error) {
	if options.Dependencies.Bursar == nil {
		return nil, errors.New("runtime dependencies require Bursar")
	}
	if strings.TrimSpace(options.TenantID) == "" {
		return nil, errors.New("runtime dependencies require a tenant ID")
	}
	tenantID, tenantSlug, _, err := normalizeIdentity(&options)
	if err != nil {
		return nil, err
	}
	if id := options.Dependencies.Bursar.TenantID(); id != "" && id != tenantID {
		return nil, errors.New("runtime tenant ID must match the Bursar tenant ID")
	}
	r := &Runtime{Bursar: options.Dependencies.Bursar, Recovery: options.Dependencies.Recovery,

		Maintenance: options.Dependencies.Maintenance, OperatorMaintenance: options.Dependencies.OperatorMaintenance,
		Worker: options.Dependencies.Worker, tenantID: tenantID, tenantSlug: tenantSlug}
	for _, component := range options.Dependencies.Components {
		if component == nil {
			return nil, errors.New("runtime dependency component must not be nil")
		}
		r.components = append(r.components, runtimeComponent{component: component})
	}
	if r.Worker != nil {
		r.components = append(r.components, runtimeComponent{component: r.Worker})
	}
	return r, nil
}

func normalizeOptions(options *Options) (string, string, bursar.ProviderEnvironment, error) {
	tenantID, tenantSlug, environment, err := normalizeIdentity(options)
	if err != nil {
		return "", "", "", err
	}
	if options.CreditsOptions.Analytics != nil || options.CreditsOptions.UsageStore != nil {
		return "", "", "", errors.New("configure usage analytics and history through the runtime usage store")
	}
	if strings.TrimSpace(options.DatabaseURL) != "" && options.Pool != nil {
		return "", "", "", errors.New("primary database URL and pool are mutually exclusive")
	}
	if strings.TrimSpace(options.DatabaseURL) == "" && options.Pool == nil {
		return "", "", "", errors.New("primary database URL or pool is required")
	}
	if strings.TrimSpace(options.OperatorDatabaseURL) == "" && options.OperatorPool == nil &&
		!options.DisableOutbox && (options.UsageSink != nil || options.ClickHouse != nil || options.BillingArchive != nil || options.S3 != nil) {
		return "", "", "", errors.New("operator database URL or pool is required for local outbox delivery")
	}
	if options.Pool != nil && options.OperatorPool != nil && options.Pool == options.OperatorPool {
		return "", "", "", errors.New("primary and operator PostgreSQL pools must be distinct")
	}
	primaryURL := strings.TrimSpace(options.DatabaseURL)
	operatorURL := strings.TrimSpace(options.OperatorDatabaseURL)
	if primaryURL != "" && operatorURL != "" && primaryURL == operatorURL {
		return "", "", "", errors.New("primary and operator database URLs must be distinct")
	}
	return tenantID, tenantSlug, environment, nil
}

func normalizeIdentity(options *Options) (string, string, bursar.ProviderEnvironment, error) {
	tenantID, err := uuid.Parse(strings.TrimSpace(options.TenantID))
	if err != nil {
		return "", "", "", fmt.Errorf("tenant ID must be a UUID: %w", err)
	}
	tenantSlug := strings.ToLower(strings.TrimSpace(options.TenantSlug))
	if tenantSlug != "" && (len(tenantSlug) > 100 || !tenantSlugPattern.MatchString(tenantSlug)) {
		return "", "", "", errors.New("tenant slug must be 1-100 lowercase alphanumeric or hyphen characters")
	}
	environment := options.ProviderEnvironment
	if environment == "" {
		environment = bursar.ProviderEnvironmentLive
	}
	if err := environment.Validate(); err != nil {
		return "", "", "", fmt.Errorf("provider environment: %w", err)
	}
	return tenantID.String(), tenantSlug, environment, nil
}

func newOperatorClient(ctx context.Context, databaseURL string, pool *pgxpool.Pool, options bursar.PostgresClientOptions) (*bursar.PostgresClient, error) {
	if pool != nil {
		if databaseURL != "" {
			return nil, errors.New("operator database URL and pool are mutually exclusive")
		}
		return bursar.NewPostgresClientFromPool(pool, options)
	}
	return bursar.NewPostgresClient(ctx, databaseURL, options)
}

func newMaintenance(store *bursar.PostgresStore, facade *bursar.Bursar) (*bursar.BursarMaintenance, error) {
	var expireGrace func(context.Context, time.Time) (int, error)
	if facade.Billing != nil {
		expireGrace = func(ctx context.Context, now time.Time) (int, error) {
			return facade.Billing.ExpirePastDueGracePeriods(ctx, now, 100)
		}
	}
	return bursar.NewBursarMaintenanceFromStore(store, expireGrace)
}

func prepareProjectionPorts(options Options, tenantID string) (UsageStore, bursar.BillingPayloadArchive, []runtimeComponent, error) {
	usageSink := options.UsageSink
	if usageSink != nil && options.ClickHouse != nil {
		return nil, nil, nil, errors.New("usage sink and ClickHouse options are mutually exclusive")
	}
	if usageSink != nil {
		id, err := uuid.Parse(strings.TrimSpace(usageSink.TenantID()))
		if err != nil || id.String() != tenantID {
			return nil, nil, nil, errors.New("usage store tenant ID must match runtime tenant ID")
		}
	}
	if options.BillingArchive != nil && options.S3 != nil {
		return nil, nil, nil, errors.New("billing archive and S3 options are mutually exclusive")
	}
	components := make([]runtimeComponent, 0, 2)
	if options.ClickHouse != nil {
		config := *options.ClickHouse
		if strings.TrimSpace(config.TenantID) == "" {
			config.TenantID = tenantID
		} else if config.TenantID != tenantID {
			return nil, nil, nil, errors.New("ClickHouse tenant ID must match runtime tenant ID")
		}
		store, err := clickhouse.NewUsageStore(config)
		if err != nil {
			return nil, nil, nil, fmt.Errorf("create ClickHouse usage store: %w", err)
		}
		usageSink = store
		components = append(components, runtimeComponent{component: store, owned: true})
	} else if component, ok := usageSink.(Component); ok {
		components = append(components, runtimeComponent{component: component})
	}

	archive := options.BillingArchive
	if options.S3 != nil {
		archiveValue, err := s3.NewBillingArchive(*options.S3)
		if err != nil {
			for index := len(components) - 1; index >= 0; index-- {
				if components[index].owned {
					_ = components[index].component.Close(context.Background())
				}
			}
			return nil, nil, nil, fmt.Errorf("create S3 billing archive: %w", err)
		}
		archive = archiveValue
		components = append(components, runtimeComponent{component: archiveValue, owned: true})
	} else if component, ok := archive.(Component); ok {
		components = append(components, runtimeComponent{component: component})
	}
	return usageSink, archive, components, nil
}

func (r *Runtime) addProjectionWorker(options Options, repository bursar.StorageProjectionRepository) error {
	if options.DisableOutbox || (r.UsageSink == nil && r.BillingArchive == nil) {
		return nil
	}
	if repository == nil || r.Recovery == nil {
		return errors.New("projection and recovery repositories are required when configuring the outbox")
	}
	handlers := make([]bursar.OutboxHandler, 0, 2)
	if r.UsageSink != nil {
		handler, err := bursar.NewUsageChargeOutboxHandler(repository, r.UsageSink)
		if err != nil {
			return fmt.Errorf("create usage outbox handler: %w", err)
		}
		handlers = append(handlers, handler)
	}
	if r.BillingArchive != nil {
		handler, err := bursar.NewBillingPayloadOutboxHandler(repository, r.BillingArchive)
		if err != nil {
			return fmt.Errorf("create billing outbox handler: %w", err)
		}
		handlers = append(handlers, handler)
	}
	workerOptions := bursar.OutboxWorkerOptions{}
	if options.Outbox != nil {
		workerOptions = *options.Outbox
	}
	worker, err := bursar.NewOutboxWorker(r.Recovery, handlers, workerOptions)
	if err != nil {
		return fmt.Errorf("create outbox worker: %w", err)
	}
	r.Worker = worker
	r.components = append(r.components, runtimeComponent{component: worker, owned: true})
	return nil
}

// Start validates lifecycle state, loads the catalog with bounded retry, and
// starts projections and the outbox worker. Failed starts are rolled back.
func (r *Runtime) Start(ctx context.Context, options ...StartOptions) error {
	if r == nil || r.Bursar == nil {
		return errors.New("runtime is not initialized")
	}
	if ctx == nil {
		return errors.New("runtime context is required")
	}
	r.lifecycleMu.Lock()
	defer r.lifecycleMu.Unlock()
	r.mu.Lock()
	if r.closed {
		r.mu.Unlock()
		return errors.New("runtime is closed")
	}
	if r.started {
		r.mu.Unlock()
		return nil
	}
	if r.startErr != nil {
		err := r.startErr
		r.mu.Unlock()
		return fmt.Errorf("runtime startup previously failed: %w", err)
	}
	r.mu.Unlock()
	startOptions := StartOptions{}
	if len(options) > 1 {
		return errors.New("runtime accepts at most one start options value")
	}
	if len(options) == 1 {
		startOptions = options[0]
	}
	if err := r.verifyTenantIdentity(ctx); err != nil {
		return err
	}
	loadCatalog := true
	if startOptions.LoadCatalog != nil {
		loadCatalog = *startOptions.LoadCatalog
	}
	if loadCatalog {
		retry := bursar.DefaultBursarRetryOptions()
		if startOptions.Retry != nil {
			retry = *startOptions.Retry
		}
		if _, err := bursar.RetryBursarOperation(ctx, func(ctx context.Context) (struct{}, error) {
			return struct{}{}, r.Bursar.Catalog.Load(ctx)
		}, retry); err != nil {
			return err
		}
	}
	for index, component := range r.components {
		if err := component.component.Start(ctx); err != nil {
			for rollback := index - 1; rollback >= 0; rollback-- {
				_ = r.components[rollback].component.Flush(ctx)
			}
			// Close even the components whose Start was not reached. Their
			// constructors can already own resources. Close must not repeat this.
			cleanup := r.closeComponents(context.Background(), false)
			r.mu.Lock()
			err = errors.Join(err, cleanup)
			r.startErr = err
			r.mu.Unlock()
			return err
		}
	}
	r.mu.Lock()
	r.started = true
	r.mu.Unlock()
	return nil
}

func (r *Runtime) verifyTenantIdentity(ctx context.Context) error {
	if r.PrimaryStore == nil {
		if r.tenantSlug != "" {
			return errors.New("tenant slug verification requires a primary PostgreSQL store")
		}
		return nil
	}
	if r.PrimaryStore.TenantID() != r.tenantID {
		return errors.New("primary PostgreSQL store tenant ID does not match the runtime")
	}
	if err := r.PrimaryStore.VerifyRuntime(ctx, r.tenantSlug); err != nil {
		return fmt.Errorf("verify primary tenant: %w", err)
	}
	// The operator connection may point at a different database.
	if r.tenantSlug == "" || r.OperatorClient == nil {
		return nil
	}
	rows, err := r.OperatorClient.Query(ctx, "SELECT bursar.resolve_active_tenant_for_trigger($1)::text AS tenant_id", r.tenantSlug)
	if err != nil {
		return fmt.Errorf("verify operator tenant slug: %w", err)
	}
	if len(rows) != 1 || rows[0]["tenant_id"] != r.tenantID {
		return fmt.Errorf("operator tenant slug %q does not match the configured tenant ID", r.tenantSlug)
	}
	return nil
}

// Health reports a local readiness snapshot. It never calls component health
// checks or touches PostgreSQL, allowing probes to be used safely on hot paths.
func (r *Runtime) Health() RuntimeHealth {
	if r == nil {
		return RuntimeHealth{Closed: true}
	}
	state := r.State()
	projectionReady := state.Started && !state.Closed &&
		(!state.Worker.Configured || state.Worker.Lifecycle == bursar.OutboxWorkerRunning)
	financialReady := state.Started && state.CatalogLoaded && !state.Closed
	return RuntimeHealth{
		Ready:           financialReady && projectionReady,
		FinancialReady:  financialReady,
		ProjectionReady: projectionReady,
		Degraded:        financialReady && !projectionReady,
		Started:         state.Started,
		Closed:          state.Closed,
		CatalogLoaded:   state.CatalogLoaded,
	}
}

// State returns a race-safe lifecycle snapshot.
func (r *Runtime) State() RuntimeState {
	if r == nil {
		return RuntimeState{Closed: true}
	}
	r.mu.Lock()
	started, closed := r.started, r.closed
	r.mu.Unlock()
	loaded := r.Bursar != nil && r.Bursar.Catalog != nil && r.Bursar.Catalog.IsLoaded()
	worker := bursar.OutboxWorkerSnapshot{Lifecycle: bursar.OutboxWorkerNotConfigured}
	if r.Worker != nil {
		worker = r.Worker.Snapshot()
	}
	return RuntimeState{Started: started, Closed: closed, CatalogLoaded: loaded, Components: len(r.components), Worker: worker}
}

// CheckDependencies performs explicit active dependency checks. Unlike Health,
// this method may query PostgreSQL, the catalog, outbox status, and component
// health implementations.
func (r *Runtime) CheckDependencies(ctx context.Context) Diagnostics {
	checked := time.Now().UTC()
	diagnostics := Diagnostics{CheckedAt: checked, Health: r.Health()}
	if r == nil {
		diagnostics.Catalog = CatalogDependencyCheck{DependencyCheck: DependencyCheck{Name: "catalog", Error: "catalog is not configured", Status: DependencyError}}
		diagnostics.Postgres = DependencyCheck{Name: "postgres", Error: "postgres is not configured", Status: DependencyUnsupported, Reason: "primary PostgreSQL store is not configured"}
		diagnostics.Outbox = OutboxDependencyCheck{DependencyCheck: DependencyCheck{Name: "outbox", Status: DependencyUnsupported, Reason: "outbox status is not configured"}, Limit: 100}
		return diagnostics
	}
	diagnostics.State = r.State()
	if diagnostics.State.Closed {
		return r.skippedDiagnostics(diagnostics)
	}
	diagnostics.Postgres = DependencyCheck{Name: "postgres", Status: DependencyUnsupported, Reason: "primary PostgreSQL store is not configured"}
	if r.Bursar == nil || r.Bursar.Catalog == nil {
		diagnostics.Catalog = CatalogDependencyCheck{DependencyCheck: DependencyCheck{Name: "catalog", Error: "catalog is not configured", Status: DependencyError}, Loaded: diagnostics.State.CatalogLoaded}
	} else {
		start := time.Now()
		revision, err := r.Bursar.Catalog.GetActive(ctx)
		// A composed runtime reads the active catalog from its primary store.
		// Use that same query for both checks so their results share a snapshot.
		if r.PrimaryStore != nil {
			diagnostics.Postgres = dependencyCheck("postgres", start, err)
		}
		catalogCheck := dependencyCheck("catalog", start, err)
		diagnostics.Catalog = CatalogDependencyCheck{DependencyCheck: catalogCheck, Loaded: diagnostics.State.CatalogLoaded}
		if revision != nil {
			diagnostics.Catalog.CurrentRevisionID = revision.ID
			diagnostics.Catalog.CurrentRevision = revision.Version
		}
	}
	if r.Recovery == nil {
		diagnostics.Outbox = OutboxDependencyCheck{DependencyCheck: DependencyCheck{Name: "outbox", Status: DependencyUnsupported, Reason: "the configured outbox store does not expose bounded status"}, Limit: 100}
	} else {
		start := time.Now()
		stats, err := r.Recovery.Stats(ctx)
		outboxCheck := dependencyCheck("outbox", start, err)
		diagnostics.Outbox = OutboxDependencyCheck{DependencyCheck: outboxCheck, Limit: 100}
		if err == nil {
			diagnostics.Outbox.Snapshot = &stats
		}
	}
	diagnostics.Components = make([]DependencyCheck, 0, len(r.components))
	componentsReady := true
	for index, component := range r.components {
		checker, ok := component.component.(HealthChecker)
		if !ok {
			diagnostics.Components = append(diagnostics.Components, DependencyCheck{Name: fmt.Sprintf("component_%d", index), Status: DependencySkipped, Skipped: true, Reason: "component does not expose an active health check"})
			continue
		}
		started := time.Now()
		check := dependencyCheck(fmt.Sprintf("component_%d", index), started, checker.Health(ctx))
		diagnostics.Components = append(diagnostics.Components, check)
		if !check.OK {
			componentsReady = false
		}
	}
	postgresReady := diagnostics.Postgres.OK || (r.PrimaryStore == nil && diagnostics.Postgres.Status == DependencyUnsupported)
	diagnostics.FinancialReady = diagnostics.Health.FinancialReady && postgresReady && diagnostics.Catalog.OK
	diagnostics.ProjectionReady = diagnostics.Health.ProjectionReady && componentsReady && (!diagnostics.State.Worker.Configured || (diagnostics.Outbox.OK && diagnostics.Outbox.Snapshot != nil && diagnostics.Outbox.Snapshot.DeadLetterCount == 0))
	diagnostics.Ready = diagnostics.FinancialReady && diagnostics.ProjectionReady
	diagnostics.Degraded = diagnostics.FinancialReady && !diagnostics.ProjectionReady
	return diagnostics
}

func dependencyCheck(name string, started time.Time, err error) DependencyCheck {
	check := DependencyCheck{Name: name, OK: err == nil, Latency: time.Since(started), Status: DependencyOK}
	if err != nil {
		check.Error = dependencyDiagnosticSummary(err, dependencyFailureFallback(name))
		check.Status = DependencyError
	}
	return check
}

func dependencyFailureFallback(name string) string {
	switch name {
	case "postgres":
		return "postgres_check_failed"
	case "catalog":
		return "catalog_check_failed"
	case "outbox":
		return "outbox_check_failed"
	default:
		return "dependency_check_failed"
	}
}

func dependencyDiagnosticSummary(err error, fallback string) string {
	code := "Error"
	if bursarErr, ok := bursar.AsBursarError(err); ok && diagnosticCodePattern.MatchString(string(bursarErr.Code)) {
		code = string(bursarErr.Code)
	}
	return fallback + ":" + code
}

func (r *Runtime) skippedDiagnostics(diagnostics Diagnostics) Diagnostics {
	diagnostics.Postgres = DependencyCheck{Name: "postgres", Status: DependencySkipped, Skipped: true, Reason: "runtime is closed"}
	diagnostics.Catalog = CatalogDependencyCheck{DependencyCheck: DependencyCheck{Name: "catalog", Status: DependencySkipped, Skipped: true, Reason: "runtime is closed"}, Loaded: diagnostics.State.CatalogLoaded}
	diagnostics.Outbox = OutboxDependencyCheck{DependencyCheck: DependencyCheck{Name: "outbox", Status: DependencySkipped, Skipped: true, Reason: "runtime is closed"}, Limit: 100}
	diagnostics.Components = make([]DependencyCheck, len(r.components))
	for index := range r.components {
		diagnostics.Components[index] = DependencyCheck{Name: fmt.Sprintf("component_%d", index), Status: DependencySkipped, Skipped: true, Reason: "runtime is closed"}
	}
	return diagnostics
}

// Flush runs one bounded pass for each started component in reverse order.
func (r *Runtime) Flush(ctx context.Context) error {
	if r == nil {
		return nil
	}
	if ctx == nil {
		return errors.New("runtime context is required")
	}
	r.lifecycleMu.Lock()
	defer r.lifecycleMu.Unlock()
	r.mu.Lock()
	closed := r.closed
	started := r.started
	r.mu.Unlock()
	if closed {
		return errors.New("runtime is closed")
	}
	if !started {
		return errors.New("runtime is not started")
	}
	var failures []error
	for index := len(r.components) - 1; index >= 0; index-- {
		if err := r.components[index].component.Flush(ctx); err != nil {
			failures = append(failures, err)
		}
	}
	return errors.Join(failures...)
}

// Close stops owned components and releases SDK-owned stores. Borrowed pools
// and caller-supplied components remain caller-owned.
func (r *Runtime) Close(ctx context.Context) error {
	if r == nil {
		return nil
	}
	if ctx == nil {
		return errors.New("runtime context is required")
	}
	r.lifecycleMu.Lock()
	defer r.lifecycleMu.Unlock()
	r.mu.Lock()
	if r.closed {
		r.mu.Unlock()
		return r.closeErr
	}
	r.closed = true
	started := r.started
	r.mu.Unlock()
	var failures []error
	if r.startErr == nil {
		failures = append(failures, r.closeComponents(ctx, started))
	}
	if r.ownsBursar {
		if r.Bursar != nil {
			failures = append(failures, r.Bursar.Close())
		} else if r.PrimaryStore != nil {
			failures = append(failures, r.PrimaryStore.Close())
		}
	}
	if r.tenantOperator != nil {
		failures = append(failures, r.tenantOperator.Close())
	}
	if r.OperatorClient != nil {
		failures = append(failures, r.OperatorClient.Close())
	}
	r.closeErr = errors.Join(failures...)
	return r.closeErr
}

func (r *Runtime) closeComponents(ctx context.Context, flush bool) error {
	var failures []error
	for i := len(r.components) - 1; i >= 0; i-- {
		c := r.components[i]
		worker, ok := c.component.(*bursar.OutboxWorker)
		if flush && (!ok || worker.Snapshot().Lifecycle != bursar.OutboxWorkerStopped) {
			failures = append(failures, c.component.Flush(ctx))
		}
		if c.owned {
			failures = append(failures, c.component.Close(ctx))
		}
	}
	return errors.Join(failures...)
}

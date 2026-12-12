package bursar

import (
	"context"
	"strings"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

// PostgresStoreOptions configures the tenant store, which always uses bursar_client.
// TenantID and ProviderEnvironment are intentionally required so a store can
// never accidentally operate against unscoped financial data.
type PostgresStoreOptions struct {
	TenantID               string
	Pool                   *pgxpool.Pool
	MaxConnections         int32
	UsageBackend           string
	BillingPayloadBackend  string
	ProviderEnvironment    ProviderEnvironment
	ConnectionTimeout      time.Duration
	StatementTimeout       time.Duration
	IdleTransactionTimeout time.Duration
	ApplicationName        string
	OnPoolError            func(error)
	Instrumentation        Instrumentation
}

// PostgresStore is the PostgreSQL implementation of CreditStore. Credit
// accounting stays inside Bursar's SQL RPCs; this type only validates,
// serializes, scopes, and maps their committed outcomes.
type PostgresStore struct {
	client              *PostgresClient
	databaseURL         string
	tenantID            string
	providerEnvironment ProviderEnvironment
}

var _ CreditStore = (*PostgresStore)(nil)

// NewPostgresStore creates a tenant-scoped store around either databaseURL or
// an application-owned options.Pool. Passing both is rejected.
func NewPostgresStore(ctx context.Context, databaseURL string, options PostgresStoreOptions) (*PostgresStore, error) {
	clientOptions, tenantID, environment, err := postgresStoreClientOptions(options)
	if err != nil {
		return nil, err
	}
	if options.Pool != nil {
		if strings.TrimSpace(databaseURL) != "" {
			return nil, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "provide either a database URL or PostgreSQL pool, not both")
		}
		client, err := NewPostgresClientFromPool(options.Pool, clientOptions)
		if err != nil {
			return nil, err
		}
		return &PostgresStore{client: client, tenantID: tenantID, providerEnvironment: environment}, nil
	}
	if strings.TrimSpace(databaseURL) == "" {
		return nil, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "database URL is required when a PostgreSQL pool is not provided")
	}
	client, err := NewPostgresClient(ctx, databaseURL, clientOptions)
	if err != nil {
		return nil, err
	}
	return &PostgresStore{
		client:              client,
		databaseURL:         databaseURL,
		tenantID:            tenantID,
		providerEnvironment: environment,
	}, nil
}

// NewPostgresStoreFromPool creates a tenant-scoped store around an
// application-owned pgx pool. Close leaves the caller's pool open.
func NewPostgresStoreFromPool(pool *pgxpool.Pool, options PostgresStoreOptions) (*PostgresStore, error) {
	if pool == nil {
		return nil, errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "PostgreSQL pool is required")
	}
	clientOptions, tenantID, environment, err := postgresStoreClientOptions(options)
	if err != nil {
		return nil, err
	}
	client, err := NewPostgresClientFromPool(pool, clientOptions)
	if err != nil {
		return nil, err
	}
	return &PostgresStore{client: client, tenantID: tenantID, providerEnvironment: environment}, nil
}

func postgresStoreClientOptions(options PostgresStoreOptions) (PostgresClientOptions, string, ProviderEnvironment, error) {
	tenantID, err := normalizeTenantID(options.TenantID)
	if err != nil {
		return PostgresClientOptions{}, "", "", err
	}
	if options.ProviderEnvironment == "" {
		return PostgresClientOptions{}, "", "", errorf(ErrorCodeConfig, ErrorCategoryInvalidRequest, "provider environment is required for PostgresStore")
	}
	if err := options.ProviderEnvironment.Validate(); err != nil {
		return PostgresClientOptions{}, "", "", NewError("invalid provider environment", ErrorOptions{
			Code:     ErrorCodeConfig,
			Category: ErrorCategoryInvalidRequest,
			Cause:    err,
		})
	}
	return PostgresClientOptions{
		TenantID:               tenantID,
		UsageBackend:           options.UsageBackend,
		BillingPayloadBackend:  options.BillingPayloadBackend,
		ProviderEnvironment:    options.ProviderEnvironment,
		ConnectionTimeout:      options.ConnectionTimeout,
		StatementTimeout:       options.StatementTimeout,
		IdleTransactionTimeout: options.IdleTransactionTimeout,
		MaxConnections:         options.MaxConnections,
		ApplicationName:        options.ApplicationName,
		OnPoolError:            options.OnPoolError,
		Instrumentation:        options.Instrumentation,
	}, tenantID, options.ProviderEnvironment, nil
}

// TenantID returns the validated UUID attached to every store transaction.
func (s *PostgresStore) TenantID() string {
	if s == nil {
		return ""
	}
	return s.tenantID
}

// ProviderEnvironment returns the explicit financial-provider namespace used
// by catalog and credit operations.
func (s *PostgresStore) ProviderEnvironment() ProviderEnvironment {
	if s == nil {
		return ""
	}
	return s.providerEnvironment
}

// DatabaseURL returns the supplied connection string for SDK-owned pools. It
// returns an error for caller-owned pools so credentials are not synthesized.
func (s *PostgresStore) DatabaseURL() (string, error) {
	if s == nil || s.client == nil {
		return "", NewError("PostgreSQL store is not initialized", ErrorOptions{Code: ErrorCodeStoreClosed, Category: ErrorCategoryUnavailable})
	}
	if !s.client.OwnsPool() {
		return "", NewError("PostgresStore uses an application-owned pool", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryConflict})
	}
	return s.databaseURL, nil
}

// Close releases only resources owned by the store.
func (s *PostgresStore) Close() error {
	if s == nil || s.client == nil {
		return nil
	}
	return s.client.Close()
}

type postgresStoreTxKey struct{}
type postgresStoreTxContext struct {
	client      *PostgresClient
	tx          *PostgresTransaction
	tenantID    string
	environment ProviderEnvironment
}

func (s *PostgresStore) withTx(ctx context.Context, callback func(context.Context, *PostgresTransaction) error) error {
	if s == nil || s.client == nil {
		return NewError("PostgreSQL store is not initialized", ErrorOptions{Code: ErrorCodeStoreClosed, Category: ErrorCategoryUnavailable})
	}
	if active, ok := ctx.Value(postgresStoreTxKey{}).(postgresStoreTxContext); ok {
		if active.client != s.client || active.tenantID != s.tenantID || active.environment != s.providerEnvironment {
			return NewStoreError("cannot combine different PostgreSQL stores in one transaction", ErrorOptions{})
		}
		return callback(ctx, active.tx)
	}
	return s.client.WithTx(ctx, func(ctx context.Context, tx *PostgresTransaction) error {
		return callback(context.WithValue(ctx, postgresStoreTxKey{}, postgresStoreTxContext{client: s.client, tx: tx, tenantID: s.tenantID, environment: s.providerEnvironment}), tx)
	})
}

// Decode inside the tenant transaction. A malformed receipt must roll back
// the RPC just like a database error, including when the store joins a caller's transaction.
func rpcRows[T any](ctx context.Context, store *PostgresStore, name string, decode func([]map[string]any) (T, error), args ...any) (result T, err error) {
	err = store.withTx(ctx, func(ctx context.Context, tx *PostgresTransaction) error {
		rows, err := tx.Call(ctx, name, args...)
		if err != nil {
			return err
		}
		result, err = decode(rows)
		return err
	})
	return result, err
}

func rpcRow[T any](ctx context.Context, store *PostgresStore, name string, decode func(map[string]any) (T, error), args ...any) (T, error) {
	return rpcRows(ctx, store, name, func(rows []map[string]any) (T, error) {
		row, err := rowRequired(rows, name)
		if err != nil {
			var zero T
			return zero, err
		}
		return decode(row)
	}, args...)
}

// Missing records and all-NULL projections are both passed to decode as nil.
func rpcOptionalRow[T any](ctx context.Context, store *PostgresStore, name string, decode func(map[string]any) (T, error), args ...any) (T, error) {
	return rpcRows(ctx, store, name, func(rows []map[string]any) (T, error) {
		return decode(rowOptional(rows))
	}, args...)
}

func rpcScalar[T any](ctx context.Context, store *PostgresStore, name string, decode func(any, string) (T, error), args ...any) (T, error) {
	return rpcRow(ctx, store, name, func(row map[string]any) (T, error) {
		value, err := firstScalar(row, name)
		if err != nil {
			var zero T
			return zero, err
		}
		return decode(value, name)
	}, args...)
}

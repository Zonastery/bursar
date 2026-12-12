package runtime

import (
	"context"
	"time"

	bursar "github.com/Zonastery/bursar/golang/v3"
)

type usageBackendGuard interface {
	WithUsageBackend(context.Context, string, func() error) error
}

type guardedUsage struct {
	store  usageBackendGuard
	target UsageStore
}

// Hold the shared cutover lock until the external read has finished.
func readUsage[T any](ctx context.Context, store usageBackendGuard, read func() (T, error)) (T, error) {
	var value T
	err := store.WithUsageBackend(ctx, "clickhouse", func() error {
		var readErr error
		value, readErr = read()
		return readErr
	})
	return value, err
}

func (g guardedUsage) SpendByUser(ctx context.Context, start, end time.Time) ([]bursar.SpendByUserRow, error) {
	return readUsage(ctx, g.store, func() ([]bursar.SpendByUserRow, error) {
		return g.target.SpendByUser(ctx, start, end)
	})
}

func (g guardedUsage) SpendByModel(ctx context.Context, start, end time.Time) ([]bursar.SpendByModelRow, error) {
	return readUsage(ctx, g.store, func() ([]bursar.SpendByModelRow, error) {
		return g.target.SpendByModel(ctx, start, end)
	})
}

func (g guardedUsage) TopUsers(ctx context.Context, limit int, start, end time.Time) ([]bursar.TopUserRow, error) {
	return readUsage(ctx, g.store, func() ([]bursar.TopUserRow, error) {
		return g.target.TopUsers(ctx, limit, start, end)
	})
}

func (g guardedUsage) DailySpend(ctx context.Context, start, end time.Time) ([]bursar.DailySpendRow, error) {
	return readUsage(ctx, g.store, func() ([]bursar.DailySpendRow, error) {
		return g.target.DailySpend(ctx, start, end)
	})
}

func (g guardedUsage) AggregateStats(ctx context.Context, start, end time.Time) (bursar.AggregateStats, error) {
	return readUsage(ctx, g.store, func() (bursar.AggregateStats, error) {
		return g.target.AggregateStats(ctx, start, end)
	})
}

func (g guardedUsage) ListUsageCharges(ctx context.Context, user string, options bursar.ListUsageChargesOptions) (bursar.UsageChargePage, error) {
	return readUsage(ctx, g.store, func() (bursar.UsageChargePage, error) {
		return g.target.ListUsageCharges(ctx, user, options)
	})
}

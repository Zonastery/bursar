// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package bursar

import (
	"context"
	"errors"
	"testing"
)

func TestCreditsQuotaEventsAndLowBalanceStateRemainFailureIsolated(t *testing.T) {
	threshold := 80.0
	store := &creditsSurfaceStore{quotaEvents: []QuotaEvent{
		{QuotaKey: "monthly", Operation: "completion", Measure: "tokens", EventType: "threshold", ThresholdPercent: &threshold, UsageChargeID: "usage-1", IdempotencyKey: "charge-1"},
		{QuotaKey: "monthly", Operation: "completion", Measure: "tokens", EventType: "blocked", UsageChargeID: "usage-2", IdempotencyKey: "charge-1"},
		{QuotaKey: "monthly", EventType: "future_event", IdempotencyKey: "charge-1"},
	}}
	emitter := NewCreditEventEmitter()
	var emitted []CreditEventType
	emitter.On(CreditEventQuotaThreshold, func(_ context.Context, event CreditEvent) { emitted = append(emitted, event.Type) })
	emitter.On(CreditEventQuotaBlocked, func(_ context.Context, event CreditEvent) { emitted = append(emitted, event.Type) })
	service, err := NewCreditsService(store, CreditsServiceOptions{
		EventSink: emitter,
		LowBalance: LowBalanceConfig{
			Thresholds: []Amount{MustAmount("5"), MustAmount("10")},
		},
	})
	if err != nil {
		t.Fatal(err)
	}

	service.emitQuotaEvents(context.Background(), "account-1", "charge-1")
	if len(emitted) != 2 || emitted[0] != CreditEventQuotaThreshold || emitted[1] != CreditEventQuotaBlocked {
		t.Fatalf("quota events = %v", emitted)
	}
	service.emitQuotaEvents(context.Background(), "account-1", " ")
	store.quotaEventsErr = errors.New("history unavailable")
	service.emitQuotaEvents(context.Background(), "account-1", "charge-2")
	var nilService *CreditsService
	nilService.emitQuotaEvents(context.Background(), "account-1", "charge-3")
	if len(emitted) != 2 {
		t.Fatalf("failed quota reads emitted events: %v", emitted)
	}

	var crossed []Amount
	emitter.On(CreditEventLowBalance, func(_ context.Context, event CreditEvent) {
		crossed = append(crossed, event.Data["threshold"].(Amount))
	})
	service.emitLowBalance(context.Background(), "account-1", MustAmount("20"), MustAmount("4"))
	service.emitLowBalance(context.Background(), "account-1", MustAmount("4"), MustAmount("3"))
	service.emitLowBalance(context.Background(), "account-1", MustAmount("12"), MustAmount("8"))
	if len(crossed) != 2 || !crossed[0].Equal(MustAmount("5")) || !crossed[1].Equal(MustAmount("10")) {
		t.Fatalf("crossings = %v", crossed)
	}
}

func TestCreditsSmallFinancialBoundaryHelpers(t *testing.T) {
	if got := metricDimensionString(map[string]any{"model": " gpt-5 "}, "model"); got != " gpt-5 " {
		t.Fatalf("model dimension = %q", got)
	}
	if got := metricDimensionString(map[string]any{"model": 5}, "model"); got != "" {
		t.Fatalf("non-string dimension = %q", got)
	}
	if _, err := scopedOperationKey("operation", " "); err == nil {
		t.Fatal("empty operation suffix was accepted")
	}
	if got := firstNonEmpty(" ", " value ", "fallback"); got != " value " {
		t.Fatalf("first non-empty value = %q", got)
	}
	if got := firstNonEmpty(" ", ""); got != "" {
		t.Fatalf("empty values produced %q", got)
	}
}

type revokeCrossingStore struct {
	*creditsSurfaceStore
	revoked Amount
}

func (s *revokeCrossingStore) RevokeCreditsByEntryType(context.Context, string, string) (RevokeCreditsResult, error) {
	return RevokeCreditsResult{Revoked: s.revoked, BalanceAfter: MustAmount("4")}, nil
}

func TestTeamAndRevocationLowBalanceCrossings(t *testing.T) {
	ctx := context.Background()
	replay := false
	store := &revokeCrossingStore{creditsSurfaceStore: &creditsSurfaceStore{deductTeam: func(_ context.Context, teamID, userID string, _ Amount, _ TeamDeductionOptions) (TeamDeductionResult, error) {
		balance := MustAmount("4")
		return TeamDeductionResult{TeamID: teamID, UserID: userID, Amount: MustAmount("3"), TeamBalanceAfter: &balance, Idempotent: replay}, nil
	}}, revoked: MustAmount("3")}
	var events []CreditEvent
	emitter := NewCreditEventEmitter()
	emitter.On(CreditEventLowBalance, func(_ context.Context, event CreditEvent) { events = append(events, event) })
	service, err := NewCreditsService(store, CreditsServiceOptions{EventSink: emitter, LowBalance: LowBalanceConfig{Thresholds: []Amount{MustAmount("5")}}})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := service.DeductTeam(ctx, "team", "user", MustAmount("3"), TeamDeductionOptions{IdempotencyKey: "team-key"}); err != nil {
		t.Fatal(err)
	}
	replay = true
	if _, err := service.DeductTeam(ctx, "team", "user", MustAmount("3"), TeamDeductionOptions{IdempotencyKey: "team-key"}); err != nil {
		t.Fatal(err)
	}
	if _, err := service.RevokeCreditsByEntryType(ctx, "user", "grant"); err != nil {
		t.Fatal(err)
	}
	store.revoked = DecimalZero
	if _, err := service.RevokeCreditsByEntryType(ctx, "user", "grant"); err != nil {
		t.Fatal(err)
	}
	if len(events) != 2 || events[0].Data["team_id"] != "team" || events[1].Data["team_id"] != nil {
		t.Fatalf("low-balance events = %#v", events)
	}
	store.deductTeam = func(context.Context, string, string, Amount, TeamDeductionOptions) (TeamDeductionResult, error) {
		return TeamDeductionResult{}, errors.New("storage failed")
	}
	if _, err := service.DeductTeam(ctx, "team", "user", MustAmount("3"), TeamDeductionOptions{IdempotencyKey: "failed"}); err == nil {
		t.Fatal("storage failure was ignored")
	}
	store.deductTeam = func(context.Context, string, string, Amount, TeamDeductionOptions) (TeamDeductionResult, error) {
		return TeamDeductionResult{ErrorCode: "not_team_member"}, nil
	}
	if _, err := service.DeductTeam(ctx, "team", "user", MustAmount("3"), TeamDeductionOptions{IdempotencyKey: "denied"}); err == nil {
		t.Fatal("team denial was ignored")
	}
	store.deductTeam = func(context.Context, string, string, Amount, TeamDeductionOptions) (TeamDeductionResult, error) {
		return TeamDeductionResult{}, nil
	}
	if _, err := service.DeductTeam(ctx, "team", "user", MustAmount("3"), TeamDeductionOptions{IdempotencyKey: "missing-balance"}); err == nil {
		t.Fatal("missing committed balance was accepted")
	}
}

func TestPostDeductionCopiesBreakdownAndSignalsSettlementOverdraft(t *testing.T) {
	var events []CreditEventType
	emitter := NewCreditEventEmitter()
	emitter.On(CreditEventOverdraft, func(_ context.Context, event CreditEvent) { events = append(events, event.Type) })
	service, err := NewCreditsService(&creditsSurfaceStore{}, CreditsServiceOptions{EventSink: emitter})
	if err != nil {
		t.Fatal(err)
	}
	balance := MustAmount("-1")
	result := DeductionResult{BalanceAfter: &balance, Amount: MustAmount("2"), BucketBreakdown: map[string]Amount{"grant": MustAmount("2")}}
	copy := cloneDeductionResult(result)
	copy.BucketBreakdown["grant"] = DecimalZero
	if !result.BucketBreakdown["grant"].Equal(MustAmount("2")) {
		t.Fatal("breakdown aliases original")
	}
	service.emitPostDeduction(context.Background(), "user", PostDeductionSourceSettle, result)
	if len(events) != 1 {
		t.Fatalf("overdraft events = %v", events)
	}
	service.emitPostDeduction(context.Background(), "user", PostDeductionSourceDeduct, result)
	service.emitPostDeduction(context.Background(), "user", PostDeductionSourceRaw, DeductionResult{})
	if len(events) != 1 {
		t.Fatalf("unexpected overdraft events = %v", events)
	}
}

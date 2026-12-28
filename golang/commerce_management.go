// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package bursar

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"sort"
	"strings"
	"time"
)

var (
	currentSubscriptionStatuses   = []string{"active", "trialing", "past_due", "incomplete"}
	blockingSubscriptionStatuses  = []string{"active", "trialing", "past_due", "incomplete"}
	cancellableSubscriptionStates = []string{"active", "trialing", "past_due", "incomplete", "unpaid", "paused"}
	terminalSubscriptionStatuses  = []string{"canceled", "unpaid", "paused", "incomplete_expired", "expired"}
)

func (s *CommerceService) requireState() (CommerceStateStore, error) {
	if s == nil || s.state == nil {
		return nil, NewError("core billing state is unavailable for this commerce operation", ErrorOptions{
			Code:      ErrorCodeCoreBillingDataUnavailable,
			Category:  ErrorCategoryUnavailable,
			Retryable: true,
		})
	}
	return s.state, nil
}

// GetCheckoutStatus returns a subject-scoped checkout status and reconciles a
// completed, failed, or expired provider session into its durable intent. The
// provider remains advisory; verified webhooks remain the authoritative
// financial lifecycle input.
func (s *CommerceService) GetCheckoutStatus(ctx context.Context, intentID, subjectID string) (CheckoutStatusResult, error) {
	intent, err := s.GetCheckoutIntent(ctx, intentID, subjectID)
	if err != nil {
		return CheckoutStatusResult{}, err
	}
	if intent == nil {
		return CheckoutStatusResult{}, NewError("checkout intent was not found", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
	}
	status, err := s.resolveCheckoutStatus(ctx, *intent, subjectID)
	if err != nil {
		return CheckoutStatusResult{}, err
	}
	return CheckoutStatusResult{IntentID: intent.ID, Status: status}, nil
}

func (s *CommerceService) resolveCheckoutStatus(ctx context.Context, intent CheckoutIntent, subjectID string) (CheckoutStatus, error) {
	switch strings.ToLower(strings.TrimSpace(intent.Status)) {
	case "completed":
		return CheckoutStatusSucceeded, nil
	case "failed", "cancelled", "canceled":
		return CheckoutStatusFailed, nil
	case "expired":
		return CheckoutStatusExpired, nil
	case "open", "":
		// Continue with expiry/provider reconciliation.
	default:
		return CheckoutStatusFailed, nil
	}
	if !intent.ExpiresAt.IsZero() && !intent.ExpiresAt.After(time.Now().UTC()) {
		if err := s.store.UpdateCheckoutIntent(ctx, intent.ID, subjectID, CheckoutIntentUpdate{Status: "expired"}); err != nil {
			return "", err
		}
		return CheckoutStatusExpired, nil
	}
	if strings.TrimSpace(intent.ProviderSessionID) == "" || s.providers == nil {
		return CheckoutStatusPending, nil
	}
	provider, err := s.providers.Get(ctx, intent.Provider)
	if err != nil {
		return "", err
	}
	statusProvider, ok := provider.(CheckoutStatusProvider)
	if !ok {
		return CheckoutStatusPending, nil
	}
	providerStatus, err := statusProvider.GetCheckoutSessionStatus(ctx, intent.ProviderSessionID)
	if err != nil {
		return "", err
	}
	status := strings.ToLower(strings.TrimSpace(providerStatus))
	var durableStatus string
	var result CheckoutStatus
	switch status {
	case "complete", "completed", "paid", "succeeded":
		durableStatus, result = "completed", CheckoutStatusSucceeded
	case "expired":
		durableStatus, result = "expired", CheckoutStatusExpired
	case "failed", "cancelled", "canceled", "requires_payment_method":
		durableStatus, result = "failed", CheckoutStatusFailed
	default:
		return CheckoutStatusPending, nil
	}
	if err := s.store.UpdateCheckoutIntent(ctx, intent.ID, subjectID, CheckoutIntentUpdate{Status: durableStatus}); err != nil {
		return "", err
	}
	return result, nil
}

// CancelSubscription requests cancellation of one account-owned current
// subscription. The final state is provider-webhook-owned, so a successful
// response is marked Pending rather than claiming an immediate cancellation.
func (s *CommerceService) CancelSubscription(ctx context.Context, input SubscriptionCommandInput) (SubscriptionCommandResult, error) {
	accountID, operationKey, err := validateSubscriptionCommand(input)
	if err != nil {
		return SubscriptionCommandResult{}, err
	}
	subscription, err := s.subscriptionForCommand(ctx, accountID, input.SubscriptionID, currentSubscriptionStatuses)
	if err != nil {
		return SubscriptionCommandResult{}, err
	}
	if subscription == nil {
		return SubscriptionCommandResult{}, NewError("no active subscription was found", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
	}
	if !slices.Contains(cancellableSubscriptionStates, subscription.Status) || subscription.CancelAtPeriodEnd {
		return SubscriptionCommandResult{OK: true}, nil
	}
	provider, err := s.providers.Get(ctx, subscription.Provider)
	if err != nil {
		return SubscriptionCommandResult{}, err
	}
	cancellation, ok := provider.(SubscriptionCancellationProvider)
	if !ok {
		return SubscriptionCommandResult{}, providerCapabilityError(provider.Name(), "cancel_subscription")
	}
	if err := cancellation.CancelSubscription(ctx, subscription.ProviderSubscriptionID, operationKey); err != nil {
		return SubscriptionCommandResult{}, err
	}
	return SubscriptionCommandResult{OK: true, Pending: true}, nil
}

// ReactivateSubscription removes a scheduled cancellation for one
// account-owned subscription when the configured provider supports it.
func (s *CommerceService) ReactivateSubscription(ctx context.Context, input SubscriptionCommandInput) (SubscriptionCommandResult, error) {
	accountID, operationKey, err := validateSubscriptionCommand(input)
	if err != nil {
		return SubscriptionCommandResult{}, err
	}
	subscription, err := s.subscriptionForCommand(ctx, accountID, input.SubscriptionID, nil)
	if err != nil {
		return SubscriptionCommandResult{}, err
	}
	if subscription == nil {
		return SubscriptionCommandResult{}, NewError("no subscription was found", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
	}
	if subscription.Status == "active" && !subscription.CancelAtPeriodEnd {
		return SubscriptionCommandResult{OK: true}, nil
	}
	provider, err := s.providers.Get(ctx, subscription.Provider)
	if err != nil {
		return SubscriptionCommandResult{}, err
	}
	reactivation, ok := provider.(SubscriptionReactivationProvider)
	if !ok {
		return SubscriptionCommandResult{}, providerCapabilityError(provider.Name(), "reactivate_subscription")
	}
	if err := reactivation.ReactivateSubscription(ctx, subscription.ProviderSubscriptionID, operationKey); err != nil {
		return SubscriptionCommandResult{}, err
	}
	return SubscriptionCommandResult{OK: true, Pending: true}, nil
}

// CancelAllSubscriptions cancels all eligible subscriptions for an account.
// Each provider call gets a stable child key derived from OperationKey, making
// a retry safe even after a partial provider outage.
func (s *CommerceService) CancelAllSubscriptions(ctx context.Context, accountID, operationKey string) (CancelAllSubscriptionsResult, error) {
	accountID, err := requireText(accountID, "account ID")
	if err != nil {
		return CancelAllSubscriptionsResult{}, err
	}
	operationKey, err = requireStableKey(operationKey, "cancel all operation key")
	if err != nil {
		return CancelAllSubscriptionsResult{}, err
	}
	state, err := s.requireState()
	if err != nil {
		return CancelAllSubscriptionsResult{}, err
	}
	subscriptions, err := state.ListBillingSubscriptions(ctx, accountID)
	if err != nil {
		return CancelAllSubscriptionsResult{}, err
	}
	sort.Slice(subscriptions, func(left, right int) bool {
		if subscriptions[left].Provider != subscriptions[right].Provider {
			return subscriptions[left].Provider < subscriptions[right].Provider
		}
		return subscriptions[left].ProviderSubscriptionID < subscriptions[right].ProviderSubscriptionID
	})
	result := CancelAllSubscriptionsResult{AccountID: accountID, Subscriptions: make([]SubscriptionCancellationResult, 0, len(subscriptions))}
	for _, subscription := range subscriptions {
		if !slices.Contains(cancellableSubscriptionStates, subscription.Status) || subscription.CancelAtPeriodEnd {
			continue
		}
		childKey, keyErr := commerceScopedKey(operationKey, subscription.Provider+":"+subscription.ProviderSubscriptionID)
		if keyErr != nil {
			return result, keyErr
		}
		command, commandErr := s.CancelSubscription(ctx, SubscriptionCommandInput{
			AccountID: accountID, SubscriptionID: subscription.ProviderSubscriptionID, OperationKey: childKey,
		})
		item := SubscriptionCancellationResult{Provider: subscription.Provider, ProviderSubscriptionID: subscription.ProviderSubscriptionID, Canceled: command.OK}
		if commandErr != nil {
			item.Canceled = false
			item.Error = commandErr.Error()
		}
		result.Subscriptions = append(result.Subscriptions, item)
		if item.Canceled {
			result.CanceledCount++
		}
	}
	for _, item := range result.Subscriptions {
		if !item.Canceled {
			return result, NewError("one or more subscriptions could not be cancelled", ErrorOptions{Code: ErrorCodeBilling, Category: ErrorCategoryUnavailable, Details: map[string]any{"account_id": accountID, "failed_subscription": item.ProviderSubscriptionID}})
		}
	}
	return result, nil
}

// GetAccountSubscriptionSummary returns the account-scoped lifecycle and
// entitlement summary used by self-service billing views.
func (s *CommerceService) GetAccountSubscriptionSummary(ctx context.Context, accountID string) (AccountSubscriptionSummary, error) {
	accountID, err := requireText(accountID, "account ID")
	if err != nil {
		return AccountSubscriptionSummary{}, err
	}
	state, err := s.requireState()
	if err != nil {
		return AccountSubscriptionSummary{}, err
	}
	subscription, err := state.GetBillingSubscription(ctx, accountID, nil)
	if err != nil {
		return AccountSubscriptionSummary{}, err
	}
	entitlement, err := s.credits.GetUserPlan(ctx, accountID)
	if err != nil {
		return AccountSubscriptionSummary{}, err
	}
	var pending *BillingSubscriptionChange
	if subscription != nil && subscription.ProviderSubscriptionID != "" {
		pending, err = state.GetOpenBillingSubscriptionChange(ctx, subscription.Provider, subscription.ProviderSubscriptionID)
		if err != nil {
			return AccountSubscriptionSummary{}, err
		}
	}
	return buildSubscriptionSummary(accountID, subscription, entitlement, pending), nil
}

// PreviewPlanChange obtains a fresh provider quote for an account-owned
// subscription. The quote must be fingerprinted and revalidated by
// ConfirmPlanChange before a provider mutation is attempted.
func (s *CommerceService) PreviewPlanChange(ctx context.Context, input PreviewPlanChangeInput) (PlanChangePreviewResult, error) {
	planContext, err := s.planChangeContext(ctx, input)
	if err != nil {
		return PlanChangePreviewResult{}, err
	}
	if planContext.classification == PlanChangeUnchanged {
		return PlanChangePreviewResult{Unchanged: true, Classification: PlanChangeUnchanged, PlanKey: planContext.targetPlan, Interval: planContext.targetInterval}, nil
	}
	previewProvider, ok := planContext.provider.(PlanChangePreviewProvider)
	if !ok {
		return PlanChangePreviewResult{}, providerCapabilityError(planContext.provider.Name(), "preview_plan_change")
	}
	preview, err := previewProvider.PreviewPlanChange(ctx, planContext.providerRequest(""))
	if err != nil {
		return PlanChangePreviewResult{}, err
	}
	fingerprint, err := planChangeQuoteFingerprint(preview)
	if err != nil {
		return PlanChangePreviewResult{}, err
	}
	return PlanChangePreviewResult{
		Classification:   planContext.classification,
		Scheduled:        planContext.policy.Effective == "renewal",
		PlanKey:          planContext.targetPlan,
		Interval:         planContext.targetInterval,
		Preview:          &preview,
		QuoteFingerprint: fingerprint,
	}, nil
}

// ConfirmPlanChange re-prices the change, rejects a stale quote, creates a
// durable idempotency record, and then asks the provider to perform it.
func (s *CommerceService) ConfirmPlanChange(ctx context.Context, input ConfirmPlanChangeInput) (ConfirmPlanChangeResult, error) {
	operationKey, err := requireStableKey(input.OperationKey, "plan change operation key")
	if err != nil {
		return ConfirmPlanChangeResult{}, err
	}
	accountID, err := requireText(input.AccountID, "account ID")
	if err != nil {
		return ConfirmPlanChangeResult{}, err
	}
	state, err := s.requireState()
	if err != nil {
		return ConfirmPlanChangeResult{}, err
	}
	lookup, ok := state.(BillingSubscriptionChangeLookup)
	if !ok {
		return ConfirmPlanChangeResult{}, NewStoreError("plan change receipt lookup is unavailable", ErrorOptions{})
	}
	subscription, err := state.GetBillingSubscription(ctx, accountID, currentSubscriptionStatuses)
	if err != nil {
		return ConfirmPlanChangeResult{}, err
	}
	if subscription == nil || strings.TrimSpace(subscription.ProviderSubscriptionID) == "" {
		return ConfirmPlanChangeResult{}, NewError("no active subscription was found", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
	}
	receipt, err := lookup.FindBillingSubscriptionChange(ctx, subscription.Provider, subscription.ProviderSubscriptionID, operationKey)
	if err != nil {
		return ConfirmPlanChangeResult{}, err
	}
	if receipt != nil {
		return replayPlanChange(*receipt, input)
	}
	planContext, err := s.planChangeContext(ctx, PreviewPlanChangeInput{AccountID: input.AccountID, OfferKey: input.OfferKey, Region: input.Region})
	if err != nil {
		return ConfirmPlanChangeResult{}, err
	}
	if planContext.classification == PlanChangeUnchanged {
		return ConfirmPlanChangeResult{Success: true, Unchanged: true, PlanKey: planContext.targetPlan, Interval: planContext.targetInterval}, nil
	}
	existing, err := state.GetOpenBillingSubscriptionChange(ctx, planContext.subscription.Provider, planContext.subscription.ProviderSubscriptionID)
	if err != nil {
		return ConfirmPlanChangeResult{}, err
	}
	if existing != nil {
		if existing.OperationKey == operationKey {
			return replayPlanChange(*existing, input)
		}
		return ConfirmPlanChangeResult{}, NewError("a subscription change is already pending", ErrorOptions{Code: ErrorCodeCheckoutConflict, Category: ErrorCategoryConflict, Details: map[string]any{"subscription_change_id": existing.ID}})
	}
	previewProvider, ok := planContext.provider.(PlanChangePreviewProvider)
	if !ok {
		return ConfirmPlanChangeResult{}, providerCapabilityError(planContext.provider.Name(), "preview_plan_change")
	}
	preview, err := previewProvider.PreviewPlanChange(ctx, planContext.providerRequest(""))
	if err != nil {
		return ConfirmPlanChangeResult{}, err
	}
	fingerprint, err := planChangeQuoteFingerprint(preview)
	if err != nil {
		return ConfirmPlanChangeResult{}, err
	}
	if strings.TrimSpace(input.QuoteFingerprint) == "" || input.QuoteFingerprint != fingerprint {
		return ConfirmPlanChangeResult{}, NewError("the financial preview changed", ErrorOptions{Code: ErrorCodeQuoteChanged, Category: ErrorCategoryConflict, Details: map[string]any{"quote_fingerprint": fingerprint}})
	}
	scheduled := planContext.policy.Effective == "renewal"
	effectiveAt := preview.EffectiveAt
	if scheduled {
		if preview.NextBillingDate == nil {
			return ConfirmPlanChangeResult{}, NewError("provider did not return the scheduled change date", ErrorOptions{Code: ErrorCodeCoreBillingDataUnavailable, Category: ErrorCategoryUnavailable, Retryable: true})
		}
		effectiveAt = *preview.NextBillingDate
	}
	changeProvider, ok := planContext.provider.(PlanChangeProvider)
	if !ok {
		return ConfirmPlanChangeResult{}, providerCapabilityError(planContext.provider.Name(), "change_plan")
	}
	change, err := state.CreateBillingSubscriptionChange(ctx, BillingSubscriptionChangeCreate{
		Provider:               planContext.subscription.Provider,
		ProviderSubscriptionID: planContext.subscription.ProviderSubscriptionID,
		ToOfferID:              planContext.offer.ID,
		Region:                 input.Region,
		ToOfferKey:             input.OfferKey,
		ToPlanKey:              planContext.targetPlan,
		ToInterval:             planContext.targetInterval,
		Effective:              planContext.policy.Effective,
		EffectiveAt:            effectiveAt,
		ProrationBehavior:      planContext.policy.Proration,
		OperationKey:           operationKey,
		QuoteFingerprint:       fingerprint,
	})
	if err != nil {
		return ConfirmPlanChangeResult{}, err
	}
	if !change.Created {
		return replayPlanChange(change, input)
	}
	providerChangeKey, err := commerceScopedKey(change.ID, "plan-change:"+subscription.Provider+":"+subscription.ProviderSubscriptionID)
	if err != nil {
		return ConfirmPlanChangeResult{}, err
	}
	if change.State != "awaiting_payment" && change.State != "scheduled" {
		return ConfirmPlanChangeResult{}, NewError("plan change operation is terminal; use a new operation key", ErrorOptions{Code: ErrorCodeCheckoutConflict, Category: ErrorCategoryConflict})
	}
	var reactivated bool
	if planContext.subscription.CancelAtPeriodEnd {
		provider, ok := planContext.provider.(SubscriptionReactivationProvider)
		if !ok {
			failure := providerCapabilityError(planContext.provider.Name(), "reactivate_subscription")
			message := failure.Error()
			_ = state.UpdateBillingSubscriptionChange(ctx, change.ID, BillingSubscriptionChangeUpdate{State: stringPointer("failed"), ErrorMessage: &message})
			return ConfirmPlanChangeResult{}, failure
		}
		if _, ok := planContext.provider.(SubscriptionCancellationProvider); !ok {
			failure := providerCapabilityError(planContext.provider.Name(), "cancel_subscription")
			message := failure.Error()
			_ = state.UpdateBillingSubscriptionChange(ctx, change.ID, BillingSubscriptionChangeUpdate{State: stringPointer("failed"), ErrorMessage: &message})
			return ConfirmPlanChangeResult{}, failure
		}
		keepKey, keyErr := commerceScopedKey(providerChangeKey, "keep-cancellation")
		if keyErr != nil {
			message := keyErr.Error()
			_ = state.UpdateBillingSubscriptionChange(ctx, change.ID, BillingSubscriptionChangeUpdate{State: stringPointer("failed"), ErrorMessage: &message})
			return ConfirmPlanChangeResult{}, keyErr
		}
		if err := provider.ReactivateSubscription(ctx, planContext.subscription.ProviderSubscriptionID, keepKey); err != nil {
			latest, readErr := lookup.FindBillingSubscriptionChange(context.WithoutCancel(ctx), subscription.Provider, subscription.ProviderSubscriptionID, operationKey)
			if readErr != nil {
				return ConfirmPlanChangeResult{}, errors.Join(err, readErr)
			}
			if latest != nil && latest.State == "applied" {
				return replayPlanChange(*latest, input)
			}
			if !definitivePlanChangeError(err) {
				return ConfirmPlanChangeResult{}, markPlanChangeUnknown(ctx, state, change, err)
			}
			message := err.Error()
			_ = state.UpdateBillingSubscriptionChange(ctx, change.ID, BillingSubscriptionChangeUpdate{State: stringPointer("failed"), ErrorMessage: &message})
			return ConfirmPlanChangeResult{}, err
		}
		reactivated = true
	}
	providerResult, providerErr := changeProvider.ChangePlan(ctx, planContext.providerRequest(providerChangeKey))
	if providerErr != nil {
		latest, readErr := lookup.FindBillingSubscriptionChange(context.WithoutCancel(ctx), subscription.Provider, subscription.ProviderSubscriptionID, operationKey)
		if readErr != nil {
			return ConfirmPlanChangeResult{}, errors.Join(providerErr, readErr)
		}
		if latest != nil && latest.State == "applied" {
			return replayPlanChange(*latest, input)
		}
		if !definitivePlanChangeError(providerErr) {
			return ConfirmPlanChangeResult{}, markPlanChangeUnknown(ctx, state, change, providerErr)
		}
		failure := providerErr
		if reactivated {
			if provider, ok := planContext.provider.(SubscriptionCancellationProvider); ok {
				restoreKey, keyErr := commerceScopedKey(providerChangeKey, "restore-cancellation")
				if keyErr == nil {
					if restoreErr := provider.CancelSubscription(ctx, planContext.subscription.ProviderSubscriptionID, restoreKey); restoreErr != nil {
						failure = fmt.Errorf("plan change failed: %w; restoring cancellation: %v", providerErr, restoreErr)
						return ConfirmPlanChangeResult{}, markPlanChangeUnknown(ctx, state, change, failure)
					}
				}
			}
		}
		message := failure.Error()
		_ = state.UpdateBillingSubscriptionChange(ctx, change.ID, BillingSubscriptionChangeUpdate{State: stringPointer("failed"), ErrorMessage: &message})
		return ConfirmPlanChangeResult{}, failure
	}
	var providerOperationID *string
	if providerResult.ProviderOperationID != "" {
		providerOperationID = &providerResult.ProviderOperationID
	}
	if err := state.UpdateBillingSubscriptionChange(ctx, change.ID, BillingSubscriptionChangeUpdate{State: &change.State, ProviderOperationID: providerOperationID}); err != nil {
		latest, readErr := lookup.FindBillingSubscriptionChange(context.WithoutCancel(ctx), subscription.Provider, subscription.ProviderSubscriptionID, operationKey)
		if readErr == nil && latest != nil && latest.State == "applied" {
			return replayPlanChange(*latest, input)
		}
		return ConfirmPlanChangeResult{}, errors.Join(err, readErr)
	}
	return ConfirmPlanChangeResult{Success: true, Pending: true, Scheduled: scheduled, EffectiveAt: &effectiveAt, PlanKey: planContext.targetPlan, Interval: planContext.targetInterval}, nil
}

func replayPlanChange(change BillingSubscriptionChange, input ConfirmPlanChangeInput) (ConfirmPlanChangeResult, error) {
	region := strings.ToUpper(strings.TrimSpace(pointerText(input.Region)))
	if change.ToOfferKey != strings.TrimSpace(input.OfferKey) || change.Region != region || change.QuoteFingerprint == "" || change.QuoteFingerprint != input.QuoteFingerprint {
		return ConfirmPlanChangeResult{}, NewError("plan change operation key was reused with different parameters", ErrorOptions{Code: ErrorCodeCheckoutConflict, Category: ErrorCategoryConflict})
	}
	result := ConfirmPlanChangeResult{Success: true, EffectiveAt: &change.EffectiveAt, PlanKey: change.ToPlanKey, Interval: change.ToInterval}
	switch change.State {
	case "applied":
		result.Unchanged = true
	case "awaiting_payment", "scheduled":
		result.Pending = true
		result.ProviderOutcomeUnknown = change.ErrorMessage == "provider_outcome_unknown"
		result.Scheduled = change.Effective == "renewal" && !result.ProviderOutcomeUnknown
	default:
		return ConfirmPlanChangeResult{}, NewError("plan change operation is terminal; use a new operation key", ErrorOptions{Code: ErrorCodeCheckoutConflict, Category: ErrorCategoryConflict})
	}
	return result, nil
}

func definitivePlanChangeError(err error) bool {
	var providerErr *BursarError
	if !errors.As(err, &providerErr) || providerErr.Indeterminate || providerErr.Retryable {
		return false
	}
	switch providerErr.Category {
	case ErrorCategoryPaymentRequired, ErrorCategoryInvalidRequest, ErrorCategoryNotFound, ErrorCategoryForbidden:
		return true
	default:
		return false
	}
}

func markPlanChangeUnknown(ctx context.Context, state CommerceStateStore, change BillingSubscriptionChange, cause error) error {
	marker := "provider_outcome_unknown"
	// A timeout from the provider often cancels the request context. Retain a
	// bounded opportunity to record the uncertainty before returning it.
	recordCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer cancel()
	if err := state.UpdateBillingSubscriptionChange(recordCtx, change.ID, BillingSubscriptionChangeUpdate{State: &change.State, ErrorMessage: &marker}); err != nil {
		return errors.Join(cause, err)
	}
	return cause
}

// CancelScheduledPlanChange cancels an account-owned renewal-scheduled change
// through providers that expose the matching optional capability.
func (s *CommerceService) CancelScheduledPlanChange(ctx context.Context, accountID, operationKey string) error {
	accountID, err := requireText(accountID, "account ID")
	if err != nil {
		return err
	}
	operationKey, err = requireStableKey(operationKey, "scheduled plan change operation key")
	if err != nil {
		return err
	}
	subscription, err := s.subscriptionForCommand(ctx, accountID, "", currentSubscriptionStatuses)
	if err != nil {
		return err
	}
	if subscription == nil {
		return NewError("no active subscription was found", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
	}
	state, err := s.requireState()
	if err != nil {
		return err
	}
	change, err := state.GetOpenBillingSubscriptionChange(ctx, subscription.Provider, subscription.ProviderSubscriptionID)
	if err != nil {
		return err
	}
	if change == nil || change.State != "scheduled" || change.Effective != "renewal" {
		return NewError("no scheduled plan change was found", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
	}
	if change.ErrorMessage == "provider_outcome_unknown" {
		return NewError("plan change outcome is awaiting reconciliation", ErrorOptions{Code: ErrorCodeCheckoutConflict, Category: ErrorCategoryConflict})
	}
	provider, err := s.providers.Get(ctx, subscription.Provider)
	if err != nil {
		return err
	}
	cancel, ok := provider.(ScheduledPlanChangeCancellationProvider)
	if !ok {
		return providerCapabilityError(provider.Name(), "cancel_scheduled_plan_change")
	}
	if err := cancel.CancelScheduledPlanChange(ctx, subscription.ProviderSubscriptionID, change.ProviderOperationID, operationKey); err != nil {
		return err
	}
	return state.UpdateBillingSubscriptionChange(ctx, change.ID, BillingSubscriptionChangeUpdate{State: stringPointer("canceled")})
}

// CreatePortalSession creates an account-scoped hosted billing or payment
// method route using a resolved persisted customer, never a caller-provided
// provider customer ID.
func (s *CommerceService) CreatePortalSession(ctx context.Context, input PortalSessionInput) (string, error) {
	accountID, err := requireText(input.AccountID, "account ID")
	if err != nil {
		return "", err
	}
	if strings.TrimSpace(input.ReturnURL) == "" {
		return "", NewError("portal return URL is required", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest})
	}
	state, err := s.requireState()
	if err != nil {
		return "", err
	}
	subscription, err := state.GetBillingSubscription(ctx, accountID, nil)
	if err != nil {
		return "", err
	}
	providerName := ""
	if subscription != nil {
		providerName = subscription.Provider
	}
	customer, err := state.GetBillingCustomer(ctx, accountID, providerName)
	if err != nil {
		return "", err
	}
	if customer == nil || strings.TrimSpace(customer.ProviderCustomerID) == "" {
		return "", NewError("no billing customer was found", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
	}
	provider, err := s.providers.Get(ctx, customer.Provider)
	if err != nil {
		return "", err
	}
	purpose := input.Purpose
	if purpose == "" {
		purpose = PortalPurposeBilling
	}
	if purpose == PortalPurposeSubscription {
		if subscription == nil || strings.TrimSpace(subscription.ProviderSubscriptionID) == "" {
			return "", NewError("no billing subscription was found", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
		}
		if subscription.Provider != customer.Provider {
			return "", NewError("billing customer does not match subscription provider", ErrorOptions{Code: ErrorCodeCoreBillingDataUnavailable, Category: ErrorCategoryUnavailable})
		}
		portal, ok := provider.(SubscriptionPortalProvider)
		if !ok {
			return "", providerCapabilityError(provider.Name(), "create_subscription_portal_session")
		}
		return portal.CreateSubscriptionPortalSession(ctx, customer.ProviderCustomerID, subscription.ProviderSubscriptionID, input.ReturnURL)
	}
	if purpose == PortalPurposePaymentMethod {
		if subscription != nil && strings.TrimSpace(subscription.ProviderSubscriptionID) != "" {
			portals, ok := provider.(UpdatePaymentMethodProvider)
			if !ok {
				return "", providerCapabilityError(provider.Name(), "create_update_payment_method_session")
			}
			return portals.CreateUpdatePaymentMethodSession(ctx, customer.ProviderCustomerID, subscription.ProviderSubscriptionID, input.ReturnURL)
		}
		portals, ok := provider.(PaymentMethodSetupProvider)
		if !ok {
			return "", providerCapabilityError(provider.Name(), "create_payment_method_setup_session")
		}
		return portals.CreatePaymentMethodSetupSession(ctx, customer.ProviderCustomerID, input.ReturnURL, input.CancelURL)
	}
	if purpose != PortalPurposeBilling {
		return "", NewError("portal purpose is invalid", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest})
	}
	portal, ok := provider.(CustomerPortalProvider)
	if !ok {
		return "", providerCapabilityError(provider.Name(), "customer_portal")
	}
	return portal.CreateCustomerPortalSession(ctx, customer.ProviderCustomerID, input.ReturnURL)
}

// UpdatePreferences applies a partial account-owned preference update.
func (s *CommerceService) UpdatePreferences(ctx context.Context, accountID string, patch PreferencePatch) (BillingPreferences, error) {
	accountID, err := requireText(accountID, "account ID")
	if err != nil {
		return BillingPreferences{}, err
	}
	state, err := s.requireState()
	if err != nil {
		return BillingPreferences{}, err
	}
	current, err := state.GetBillingPreferences(ctx, accountID)
	if err != nil {
		return BillingPreferences{}, err
	}
	next := defaultBillingPreferences(accountID, s.preferenceDefaults)
	if current != nil {
		next = *current
		next.AccountID = accountID
	}
	if patch.AutoRecharge != nil {
		next.AutoRecharge = *patch.AutoRecharge
	}
	if patch.OverageProtection != nil {
		next.OverageProtection = *patch.OverageProtection
	}
	if patch.EmailNotifications != nil {
		next.EmailNotifications = *patch.EmailNotifications
	}
	if patch.UsageAlerts != nil {
		next.UsageAlerts = *patch.UsageAlerts
	}
	if patch.InvoiceReminders != nil {
		next.InvoiceReminders = *patch.InvoiceReminders
	}
	if err := state.UpsertBillingPreferences(ctx, next); err != nil {
		return BillingPreferences{}, err
	}
	return next, nil
}

// GetInvoiceLink verifies account ownership of a provider invoice or ledger
// document before invoking the provider's optional invoice URL capability.
func (s *CommerceService) GetInvoiceLink(ctx context.Context, input GetInvoiceLinkInput) (string, error) {
	accountID, err := requireText(input.AccountID, "account ID")
	if err != nil {
		return "", err
	}
	var providerName, documentID, paymentID string
	state, err := s.requireState()
	if err != nil {
		return "", err
	}
	ownedInvoice := false
	switch input.Document.Kind {
	case "provider_invoice":
		providerName, documentID = input.Document.Provider, input.Document.ProviderDocumentID
	case "ledger_entry":
		entry, entryErr := s.credits.GetLedgerEntry(ctx, accountID, input.Document.LedgerEntryID)
		if entryErr != nil {
			return "", entryErr
		}
		if entry != nil {
			providerName = metadataText(entry.Metadata, "provider")
			documentID = firstNonEmpty(metadataText(entry.Metadata, "provider_document_id"), metadataText(entry.Metadata, "provider_invoice_id"), metadataText(entry.Metadata, "provider_payment_id"))
			paymentID = metadataText(entry.Metadata, "provider_payment_id")
		}
	default:
		return "", NewError("invoice document kind is invalid", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest})
	}
	if strings.TrimSpace(providerName) == "" || strings.TrimSpace(documentID) == "" {
		return "", NewError("invoice was not found", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
	}
	ownedInvoice, err = state.HasBillingInvoice(ctx, accountID, providerName, documentID)
	if err != nil {
		return "", err
	}
	var ref InvoiceReference
	if ownedInvoice {
		ref.ProviderInvoiceID = documentID
	}
	requireInvoiceLink := ownedInvoice && providerName == "dodo"
	if requireInvoiceLink || (input.Document.Kind == "ledger_entry" && (!ownedInvoice || paymentID != "")) {
		type paymentLookup interface {
			GetBillingPaymentByProvider(context.Context, string, string) (*BillingPaymentRecord, error)
		}
		var paymentStore paymentLookup
		if s.billing != nil {
			paymentStore, _ = s.billing.store.(paymentLookup)
		}
		ok := paymentStore != nil
		if !ok && (!ownedInvoice || requireInvoiceLink) {
			return "", NewError("invoice was not found", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
		}
		if ok {
			paymentID = firstNonEmpty(paymentID, documentID)
			payment, paymentErr := paymentStore.GetBillingPaymentByProvider(ctx, providerName, paymentID)
			if paymentErr != nil {
				return "", paymentErr
			}
			validPayment := payment != nil && payment.AccountID == accountID && payment.Provider == providerName && payment.ProviderPaymentID == paymentID && (documentID == payment.ProviderPaymentID || documentID == payment.ProviderInvoiceID)
			if requireInvoiceLink && validPayment && payment.ProviderInvoiceID != documentID {
				validPayment = false
			}
			if !validPayment && (!ownedInvoice || requireInvoiceLink) {
				return "", NewError("invoice was not found", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
			}
			if validPayment {
				ref.ProviderPaymentID = payment.ProviderPaymentID
				if !ownedInvoice {
					ref.ProviderInvoiceID = payment.ProviderInvoiceID
				}
			}
		}
	}
	if !ownedInvoice && ref.ProviderPaymentID == "" {
		return "", NewError("invoice was not found", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
	}
	provider, err := s.providers.Get(ctx, providerName)
	if err != nil {
		return "", err
	}
	invoices, ok := provider.(InvoiceProvider)
	if !ok {
		return "", providerCapabilityError(provider.Name(), "invoice_url")
	}
	url, err := invoices.GetInvoiceURL(ctx, ref)
	if err != nil {
		return "", err
	}
	if strings.TrimSpace(url) == "" {
		return "", NewError("provider returned no invoice URL", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
	}
	return url, nil
}

// GetAccountOverview joins durable credit and commerce projections. It uses
// the same account ID for every read, avoiding unscoped provider lookups.
func (s *CommerceService) GetAccountOverview(ctx context.Context, accountID string) (AccountCommerceOverview, error) {
	accountID, err := requireText(accountID, "account ID")
	if err != nil {
		return AccountCommerceOverview{}, err
	}
	balance, err := s.credits.GetBalance(ctx, accountID)
	if err != nil {
		return AccountCommerceOverview{}, err
	}
	available, err := s.credits.GetAvailable(ctx, accountID)
	if err != nil {
		return AccountCommerceOverview{}, err
	}
	buckets, err := s.credits.GetBucketBalances(ctx, accountID)
	if err != nil {
		return AccountCommerceOverview{}, err
	}
	entitlement, err := s.credits.GetUserPlan(ctx, accountID)
	if err != nil {
		return AccountCommerceOverview{}, err
	}
	allowance, err := s.credits.CheckAllowance(ctx, accountID)
	if err != nil {
		return AccountCommerceOverview{}, err
	}
	summary, err := s.GetAccountSubscriptionSummary(ctx, accountID)
	if err != nil {
		return AccountCommerceOverview{}, err
	}
	state, err := s.requireState()
	if err != nil {
		return AccountCommerceOverview{}, err
	}
	prefs, err := state.GetBillingPreferences(ctx, accountID)
	if err != nil {
		return AccountCommerceOverview{}, err
	}
	preferences := defaultBillingPreferences(accountID, s.preferenceDefaults)
	if prefs != nil {
		preferences = *prefs
		preferences.AccountID = accountID
	}

	config, err := s.catalog.GetConfig(ctx)
	if err != nil {
		return AccountCommerceOverview{}, err
	}
	transactionsAvailable := true
	transactions := LedgerPage{}
	if page, listErr := s.credits.ListLedgerEntries(ctx, accountID, ListLedgerEntriesOptions{Limit: 50}); listErr != nil {
		transactionsAvailable = false
	} else {
		transactions = page
		transactions.Items = filterOverviewTransactions(page.Items)
	}
	usageAvailable := true
	usage := UsageChargePage{}
	includeRecordOnly := false
	if page, listErr := s.credits.ListUsageCharges(ctx, accountID, ListUsageChargesOptions{Limit: 100, IncludeRecordOnly: &includeRecordOnly}); listErr != nil {
		usageAvailable = false
	} else {
		usage = page
	}
	documentsAvailable := true
	invoices := []BillingInvoice{}
	if listed, listErr := state.ListBillingInvoices(ctx, accountID, ListBillingInvoicesOptions{}); listErr != nil {
		documentsAvailable = false
	} else {
		invoices = listed.Items
	}

	paymentMethods := []PaymentMethodInfo{}
	paymentMethodsAvailable := true
	autoRechargeAvailable := true
	var autoRecharge *AutoRechargeStatus
	if customer, customerErr := state.GetBillingCustomer(ctx, accountID, subscriptionProvider(summary.Subscription)); customerErr != nil {
		paymentMethodsAvailable = false
		autoRechargeAvailable = false
	} else if customer != nil {
		provider, providerErr := s.providers.Get(ctx, customer.Provider)
		if providerErr != nil {
			paymentMethodsAvailable = false
			autoRechargeAvailable = false
		} else {
			providerOverviewUsable := true
			methods, capable := provider.(PaymentMethodsProvider)
			if !capable {
				paymentMethodsAvailable = false
			} else if listed, methodsErr := methods.ListPaymentMethods(ctx, customer.ProviderCustomerID); methodsErr != nil {
				paymentMethodsAvailable = false
				providerOverviewUsable = false
			} else {
				paymentMethods = listed
			}
			if !providerOverviewUsable {
				autoRechargeAvailable = false
			} else if s.AutoRecharge == nil {
				autoRechargeAvailable = false
			} else if status, statusErr := s.AutoRecharge.GetStatus(ctx, accountID); statusErr != nil {
				autoRechargeAvailable = false
			} else {
				autoRecharge = status
			}
		}
	}

	allowanceRemaining := DecimalZero
	if allowance != nil {
		allowanceRemaining = allowance.AllowanceRemaining
	}
	allowanceOverview := AccountAllowanceOverview{Remaining: allowanceRemaining}
	if entitlement.Allowance != nil {
		limit := entitlement.Allowance.Amount
		allowanceOverview.Limit = &limit
	}
	if allowance != nil {
		periodStart := allowance.PeriodStart
		periodEnd := allowance.PeriodEnd
		allowanceOverview.PeriodStart = &periodStart
		allowanceOverview.PeriodEnd = &periodEnd
	}
	effectiveSpendable := available.Available.Add(allowanceRemaining)
	if entitlement.CreditPolicy != nil && entitlement.CreditPolicy.Type == "credit_line" && entitlement.CreditPolicy.CreditLimit != nil {
		effectiveSpendable = effectiveSpendable.Add(*entitlement.CreditPolicy.CreditLimit)
	}
	bucketsByKey := make(map[string]Amount, len(buckets.Buckets))
	spendOrder := make([]CreditSpendSource, 0, len(buckets.Buckets)+1)
	if entitlement.Allowance != nil {
		spendOrder = append(spendOrder, CreditSpendSource{Type: "allowance", Key: "allowance", Label: "Plan allowance", Priority: entitlement.Allowance.Priority})
	}
	for _, bucket := range buckets.Buckets {
		bucketsByKey[bucket.BucketKey] = bucket.Balance
		spendOrder = append(spendOrder, CreditSpendSource{Type: "bucket", Key: bucket.BucketKey, Label: bucket.Label, Priority: bucket.Priority})
	}
	sort.SliceStable(spendOrder, func(left, right int) bool {
		if spendOrder[left].Priority != spendOrder[right].Priority {
			return spendOrder[left].Priority < spendOrder[right].Priority
		}
		if spendOrder[left].Type != spendOrder[right].Type {
			return spendOrder[left].Type == "allowance"
		}
		return spendOrder[left].Key < spendOrder[right].Key
	})
	var display *AccountCreditDisplay
	if config.Credits.Display != nil {
		display = &AccountCreditDisplay{Currency: config.Credits.Display.Currency, UnitsPerMajor: config.Credits.Display.UnitsPerMajor}
	}
	providerInvoices := append([]BillingInvoice(nil), invoices...)
	documents := overviewDocuments(invoices, transactions.Items)
	return AccountCommerceOverview{
		AccountID: accountID, Balance: balance, Available: available, Buckets: buckets,
		Credits: AccountCreditOverview{
			LedgerBalance: balance.Balance, EffectiveSpendableBalance: effectiveSpendable,
			LifetimePurchases: balance.LifetimePurchased, Allowance: allowanceOverview,
			Buckets: append([]BucketBalance(nil), buckets.Buckets...), BucketsByKey: bucketsByKey,
			SpendOrder: spendOrder, Display: display,
		},
		Entitlement: entitlement, Allowance: allowance, SubscriptionSummary: summary,
		Subscription: summary.Subscription, PendingChange: summary.PendingChange, Preferences: preferences,
		Invoices: invoices, Transactions: transactions, Usage: usage,
		PaymentMethods: paymentMethods, Documents: documents, ProviderInvoices: providerInvoices,
		AutoRecharge: autoRecharge,
		Availability: CommerceSectionAvailability{
			PaymentMethods: paymentMethodsAvailable, Documents: documentsAvailable && transactionsAvailable,
			ProviderInvoices: documentsAvailable, Transactions: transactionsAvailable,
			Usage: usageAvailable, AutoRecharge: autoRechargeAvailable,
		},
	}, nil
}

func subscriptionProvider(subscription *CommerceSubscription) string {
	if subscription == nil {
		return ""
	}
	return strings.TrimSpace(subscription.Provider)
}

func filterOverviewTransactions(entries []LedgerEntry) []LedgerEntry {
	filtered := make([]LedgerEntry, 0, len(entries))
	for _, entry := range entries {
		if entry.EntryType != "usage" {
			filtered = append(filtered, entry)
		}
	}
	return filtered
}

func overviewDocuments(invoices []BillingInvoice, transactions []LedgerEntry) []BillingDocumentRef {
	documents := make([]BillingDocumentRef, 0, len(invoices)+len(transactions))
	for _, invoice := range invoices {
		documents = append(documents, BillingDocumentRef{
			Kind: "provider_invoice", Provider: invoice.Provider, ProviderDocumentID: invoice.ProviderInvoiceID,
			Status: invoice.Status, AmountPaidMinor: invoice.AmountPaidMinor, AmountDueMinor: invoice.AmountDueMinor,
			Currency: invoice.Currency, PeriodStart: invoice.PeriodStart, PeriodEnd: invoice.PeriodEnd,
		})
	}
	for _, entry := range transactions {
		documentID := firstNonEmpty(metadataText(entry.Metadata, "provider_document_id"), metadataText(entry.Metadata, "provider_invoice_id"), metadataText(entry.Metadata, "provider_payment_id"))
		if documentID == "" {
			continue
		}
		documents = append(documents, BillingDocumentRef{
			Kind: "ledger_entry", LedgerEntryID: entry.EntryID, Provider: metadataText(entry.Metadata, "provider"),
			ProviderDocumentID: documentID, CreatedAt: entry.CreatedAt, EntryType: entry.EntryType, Amount: entry.Amount,
		})
	}
	return documents
}

type commercePlanChangeContext struct {
	subscription   *CommerceSubscription
	provider       PaymentProvider
	offer          *BillingOffer
	targetPlan     string
	targetInterval string
	classification PlanChangeClassification
	policy         SubscriptionChangePolicy
}

func (s *CommerceService) planChangeContext(ctx context.Context, input PreviewPlanChangeInput) (commercePlanChangeContext, error) {
	accountID, err := requireText(input.AccountID, "account ID")
	if err != nil {
		return commercePlanChangeContext{}, err
	}
	offerKey, err := requireText(input.OfferKey, "target offer key")
	if err != nil {
		return commercePlanChangeContext{}, err
	}
	state, err := s.requireState()
	if err != nil {
		return commercePlanChangeContext{}, err
	}
	subscription, err := state.GetBillingSubscription(ctx, accountID, currentSubscriptionStatuses)
	if err != nil {
		return commercePlanChangeContext{}, err
	}
	if subscription == nil || strings.TrimSpace(subscription.ProviderSubscriptionID) == "" {
		return commercePlanChangeContext{}, NewError("no active subscription was found", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
	}
	config, err := s.catalog.GetConfig(ctx)
	if err != nil {
		return commercePlanChangeContext{}, err
	}
	target, found := config.Commerce.Offers[offerKey]
	if !found || target.Type != "subscription" || target.Plan == nil || target.BillingInterval == nil {
		return commercePlanChangeContext{}, NewError("target offer is not a subscription offer", ErrorOptions{Code: ErrorCodeUnknownOffer, Category: ErrorCategoryNotFound, Details: map[string]any{"offer_key": offerKey}})
	}
	region := ""
	if input.Region != nil {
		region = strings.ToUpper(strings.TrimSpace(*input.Region))
		if ok, _ := regexp.MatchString(`^[A-Z]{2}(-[A-Z0-9]{1,3})?$`, region); !ok {
			return commercePlanChangeContext{}, NewError("invalid trusted region", ErrorOptions{Code: ErrorCodeUnknownOffer, Category: ErrorCategoryInvalidRequest})
		}
	}
	if !offerIsAvailable(target.Availability, region) {
		return commercePlanChangeContext{}, NewError("target offer is outside its availability", ErrorOptions{Code: ErrorCodeUnknownOffer, Category: ErrorCategoryInvalidRequest})
	}
	provider, err := s.providers.Get(ctx, subscription.Provider)
	if err != nil {
		return commercePlanChangeContext{}, err
	}
	reference, found := target.Providers[provider.Name()]
	if !found {
		return commercePlanChangeContext{}, NewError("target offer is unavailable from the subscription provider", ErrorOptions{Code: ErrorCodeUnknownOffer, Category: ErrorCategoryNotFound, Details: map[string]any{"offer_key": offerKey, "provider": provider.Name()}})
	}
	reference, err = ResolveProviderReference(reference, s.providers.context.ProviderEnvironment)
	if err != nil {
		return commercePlanChangeContext{}, err
	}
	productID, priceID, lookupKey := providerReferenceIDs(reference)
	offer, err := state.ResolveBillingOffer(ctx, provider.Name(), productID, priceID, lookupKey)
	if err != nil {
		return commercePlanChangeContext{}, err
	}
	if offer == nil {
		return commercePlanChangeContext{}, NewError("target offer is not available in persisted billing state", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
	}
	if offer.OfferKey != offerKey {
		return commercePlanChangeContext{}, NewError("target reference resolves to a different offer", ErrorOptions{Code: ErrorCodeCoreBillingDataUnavailable, Category: ErrorCategoryUnavailable})
	}
	if subscription.OfferKey == "" {
		return commercePlanChangeContext{}, NewError("current subscription offer is unknown", ErrorOptions{Code: ErrorCodeCoreBillingDataUnavailable, Category: ErrorCategoryUnavailable})
	}
	entitlement, err := s.credits.GetUserPlan(ctx, accountID)
	if err != nil {
		return commercePlanChangeContext{}, err
	}
	currentPlan := firstNonEmpty(entitlement.PlanKey, subscription.PlanKey)
	if currentPlan == "" {
		return commercePlanChangeContext{}, NewError("current subscription plan is unknown", ErrorOptions{Code: ErrorCodeCommerceResourceNotFound, Category: ErrorCategoryNotFound})
	}
	classification, err := classifyPlanChangeWithOffer(config, currentPlan, subscription.Interval, subscription.IntervalCount, *target.Plan, target.BillingInterval.Unit, target.BillingInterval.Count, subscription.OfferKey == offer.OfferKey)
	if err != nil {
		return commercePlanChangeContext{}, err
	}
	policy := SubscriptionChangePolicy{}
	if classification != PlanChangeUnchanged {
		var exists bool
		policy, exists = config.Commerce.SubscriptionChanges[string(classification)]
		if !exists {
			return commercePlanChangeContext{}, NewError("subscription change policy is missing", ErrorOptions{Code: ErrorCodePlanChangePolicyMissing, Category: ErrorCategoryUnavailable, Retryable: true, Details: map[string]any{"classification": classification}})
		}
	}
	return commercePlanChangeContext{subscription: subscription, provider: provider, offer: offer, targetPlan: *target.Plan, targetInterval: target.BillingInterval.Unit, classification: classification, policy: policy}, nil
}

func (c commercePlanChangeContext) providerRequest(idempotencyKey string) ProviderPlanChangeRequest {
	effectiveAt := "immediately"
	if c.policy.Effective == "renewal" {
		effectiveAt = "next_billing_date"
	}
	proration := "prorated_immediately"
	if c.policy.Proration == "none" {
		proration = "do_not_bill"
	}
	return ProviderPlanChangeRequest{ProviderSubscriptionID: c.subscription.ProviderSubscriptionID, ProductID: firstNonEmpty(c.offer.PriceID, c.offer.ProductID, c.offer.LookupKey), EffectiveAt: effectiveAt, ProrationBillingMode: proration, PaymentFailure: c.policy.PaymentFailure, Quantity: 1, Metadata: map[string]string{"bursar_account_id": c.subscription.AccountID, "plan_slug": c.targetPlan, "billing_interval": c.targetInterval}, IdempotencyKey: idempotencyKey}
}

func (s *CommerceService) subscriptionForCommand(ctx context.Context, accountID, subscriptionID string, statuses []string) (*CommerceSubscription, error) {
	state, err := s.requireState()
	if err != nil {
		return nil, err
	}
	if strings.TrimSpace(subscriptionID) == "" {
		return state.GetBillingSubscription(ctx, accountID, statuses)
	}
	subscriptions, err := state.ListBillingSubscriptions(ctx, accountID)
	if err != nil {
		return nil, err
	}
	for index := range subscriptions {
		subscription := &subscriptions[index]
		if (subscription.ID == subscriptionID || subscription.ProviderSubscriptionID == subscriptionID) && (len(statuses) == 0 || slices.Contains(statuses, subscription.Status)) {
			return subscription, nil
		}
	}
	return nil, nil
}

func validateSubscriptionCommand(input SubscriptionCommandInput) (string, string, error) {
	accountID, err := requireText(input.AccountID, "account ID")
	if err != nil {
		return "", "", err
	}
	operationKey, err := requireStableKey(input.OperationKey, "subscription operation key")
	if err != nil {
		return "", "", err
	}
	return accountID, operationKey, nil
}

func buildSubscriptionSummary(accountID string, subscription *CommerceSubscription, entitlement GetUserPlanResult, pending *BillingSubscriptionChange) AccountSubscriptionSummary {
	status := ""
	planKey := entitlement.PlanKey
	if subscription != nil {
		status = subscription.Status
		if planKey == "" {
			planKey = subscription.PlanKey
		}
	}
	isCurrent := slices.Contains(currentSubscriptionStatuses, status)
	isEntitled := entitlement.PlanKey != ""
	inGrace := status == "past_due" && subscription != nil && subscription.GraceEndsAt != nil && subscription.GraceEndsAt.After(time.Now().UTC())
	access := "none"
	if isEntitled {
		if inGrace {
			access = "grace"
		} else {
			access = "entitled"
		}
	} else if status != "" {
		access = "blocked"
	}
	return AccountSubscriptionSummary{AccountID: accountID, PlanKey: planKey, Status: status, LifecycleState: firstNonEmpty(status, "none"), AccessState: access, IsCurrent: isCurrent, IsEntitled: isEntitled, IsBlockingCheckout: slices.Contains(blockingSubscriptionStatuses, status), IsCancellable: slices.Contains(cancellableSubscriptionStates, status) && (subscription == nil || !subscription.CancelAtPeriodEnd), IsTerminal: slices.Contains(terminalSubscriptionStatuses, status), Subscription: subscription, PendingChange: pending}
}

func offerIsAvailable(a *Availability, region string) bool {
	return offerIsAvailableAt(a, region, time.Now())
}

func offerIsAvailableAt(a *Availability, region string, now time.Time) bool {
	if a == nil {
		return true
	}
	if a.StartsAt != nil {
		start, err := time.Parse(time.RFC3339Nano, *a.StartsAt)
		if err != nil || start.After(now) {
			return false
		}
	}
	if a.EndsAt != nil {
		end, err := time.Parse(time.RFC3339Nano, *a.EndsAt)
		if err != nil || !end.After(now) {
			return false
		}
	}
	return len(a.Regions) == 0 || slices.Contains(a.Regions, region)
}

func classifyPlanChange(config *BursarConfig, currentPlan, currentInterval, targetPlan, targetInterval string) (PlanChangeClassification, error) {
	return classifyPlanChangeWithOffer(config, currentPlan, currentInterval, 1, targetPlan, targetInterval, 1, true)
}
func classifyPlanChangeWithOffer(config *BursarConfig, currentPlan, currentInterval string, currentCount int, targetPlan, targetInterval string, targetCount int, sameOffer bool) (PlanChangeClassification, error) {
	currentInterval = strings.ToLower(currentInterval)
	targetInterval = strings.ToLower(targetInterval)
	if !billingInterval(currentInterval) || !billingInterval(targetInterval) {
		return "", NewError("subscription cadence is unknown", ErrorOptions{Code: ErrorCodeCoreBillingDataUnavailable, Category: ErrorCategoryUnavailable})
	}
	if _, ok := config.Plans[currentPlan]; !ok {
		return "", NewError("subscription plan is absent from the active catalog", ErrorOptions{Code: ErrorCodeCoreBillingDataUnavailable, Category: ErrorCategoryUnavailable})
	}
	if _, ok := config.Plans[targetPlan]; !ok {
		return "", NewError("subscription plan is absent from the active catalog", ErrorOptions{Code: ErrorCodeCoreBillingDataUnavailable, Category: ErrorCategoryUnavailable})
	}
	if currentCount == 0 {
		currentCount = 1
	}
	if currentPlan == targetPlan {
		if currentInterval == targetInterval && currentCount == targetCount {
			if !sameOffer {
				return PlanChangeLateral, nil
			}
			return PlanChangeUnchanged, nil
		}
		return PlanChangeCadenceChange, nil
	}
	current, currentFound := config.Plans[currentPlan]
	target, targetFound := config.Plans[targetPlan]
	if !currentFound || !targetFound {
		return "", NewError("subscription plan is absent from the active catalog", ErrorOptions{Code: ErrorCodeCoreBillingDataUnavailable, Category: ErrorCategoryUnavailable, Retryable: true})
	}
	if target.Tier > current.Tier {
		return PlanChangeUpgrade, nil
	}
	if target.Tier < current.Tier {
		return PlanChangeDowngrade, nil
	}
	return PlanChangeLateral, nil
}

func providerReferenceIDs(reference ProviderReference) (productID, priceID, lookupKey string) {
	return reference.ProductID.scalar(), reference.PriceID.scalar(), reference.ExternalID.scalar()
}

func planChangeQuoteFingerprint(preview PlanChangePreview) (string, error) {
	lines := make([]map[string]any, 0, len(preview.LineItems))
	for _, line := range preview.LineItems {
		lines = append(lines, map[string]any{"productId": line.ProductID, "unitPrice": line.UnitPrice.String(), "quantity": line.Quantity, "prorationFactor": line.ProrationFactor.String(), "currency": strings.ToUpper(line.Currency), "tax": line.Tax.String(), "subtotal": line.Subtotal.String()})
	}
	payload := map[string]any{"totalAmount": preview.TotalAmount.String(), "settlementAmount": preview.SettlementAmount.String(), "currency": strings.ToUpper(preview.Currency), "recurringAmount": amountString(preview.RecurringAmount), "recurringCurrency": strings.ToUpper(preview.RecurringCurrency), "taxAmount": amountString(preview.TaxAmount), "customerCredits": amountString(preview.CustomerCredits), "nextBillingDate": timeString(preview.NextBillingDate), "lineItems": lines}
	encoded, err := json.Marshal(payload)
	if err != nil {
		return "", NewError("serialize plan change quote", ErrorOptions{Code: ErrorCodeConfig, Category: ErrorCategoryInvalidRequest, Cause: err})
	}
	digest := sha256.Sum256(encoded)
	return hex.EncodeToString(digest[:]), nil
}

func commerceScopedKey(operationKey, scope string) (string, error) {
	operationKey, err := requireStableKey(operationKey, "operation key")
	if err != nil {
		return "", err
	}
	digest := sha256.Sum256([]byte(scope))
	return requireStableKey(operationKey+":"+hex.EncodeToString(digest[:8]), "scoped operation key")
}

func providerCapabilityError(provider, capability string) error {
	return NewError("provider does not support "+capability, ErrorOptions{Code: ErrorCodeProviderCapabilityNotSupported, Category: ErrorCategoryInvalidRequest, Details: map[string]any{"provider": provider, "capability": capability}})
}

func defaultBillingPreferences(accountID string, patch PreferencePatch) BillingPreferences {
	preferences := BillingPreferences{AccountID: accountID, AutoRecharge: false, OverageProtection: true, EmailNotifications: true, UsageAlerts: true, InvoiceReminders: false}
	if patch.AutoRecharge != nil {
		preferences.AutoRecharge = *patch.AutoRecharge
	}
	if patch.OverageProtection != nil {
		preferences.OverageProtection = *patch.OverageProtection
	}
	if patch.EmailNotifications != nil {
		preferences.EmailNotifications = *patch.EmailNotifications
	}
	if patch.UsageAlerts != nil {
		preferences.UsageAlerts = *patch.UsageAlerts
	}
	if patch.InvoiceReminders != nil {
		preferences.InvoiceReminders = *patch.InvoiceReminders
	}
	return preferences
}

func metadataText(metadata CreditMetadata, key string) string {
	if metadata == nil {
		return ""
	}
	value, _ := metadata[key].(string)
	return strings.TrimSpace(value)
}

func amountString(value *Amount) any {
	if value == nil {
		return nil
	}
	return value.String()
}

func timeString(value *time.Time) any {
	if value == nil {
		return nil
	}
	return value.UTC().Format(time.RFC3339Nano)
}

func stringPointer(value string) *string { return &value }

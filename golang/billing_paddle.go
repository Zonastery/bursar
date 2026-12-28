// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package bursar

import (
	"context"

	"github.com/google/uuid"
)

// CheckoutSessionMatcher verifies that a provider's checkout transaction
// actually belongs to a server-created intent for this account.
type CheckoutSessionMatcher interface {
	CheckoutSessionMatches(ctx context.Context, intentID, accountID, provider, sessionID string) (bool, error)
}

// paddleEventAccount binds initial events to a durable checkout and later
// events to their existing financial resource. Paddle.js allows clients to set
// custom_data, so a valid webhook signature alone cannot establish ownership.
// An empty account with no error means a prerequisite has not arrived yet.
func (s *BillingService) paddleEventAccount(ctx context.Context, event BillingEvent) (string, error) {
	if event.Refund != nil || event.Dispute != nil {
		store, ok := s.store.(interface {
			GetBillingPaymentByProvider(context.Context, string, string) (*BillingPaymentRecord, error)
		})
		if !ok {
			return "", newConfigError("Paddle adjustments require a payment lookup", nil)
		}
		var paymentID string
		if event.Refund != nil {
			paymentID = event.Refund.ProviderPaymentID
		} else {
			paymentID = event.Dispute.ProviderPaymentID
		}
		payment, err := store.GetBillingPaymentByProvider(ctx, event.Provider, paymentID)
		if err != nil || payment == nil || payment.Status != "succeeded" {
			return "", err
		}
		return payment.AccountID, nil
	}

	sessionID := billingMetadataString(event.Metadata, "paddle_transaction_id")
	if sessionID != "" || event.Type == BillingEventSubscriptionCreated || event.Subscription == nil {
		intentID := billingMetadataString(event.Metadata, "checkout_intent_id")
		if sessionID == "" || len(intentID) != 36 || uuid.Validate(intentID) != nil ||
			len(event.AccountID) != 36 || uuid.Validate(event.AccountID) != nil ||
			(event.Payment != nil && event.Payment.ProviderPaymentID != sessionID) {
			return "", NewError("invalid Paddle checkout identity", ErrorOptions{Code: ErrorCodeBilling, Category: ErrorCategoryInvalidRequest})
		}
		store, ok := s.store.(CheckoutSessionMatcher)
		if !ok {
			return "", newConfigError("Paddle requires checkout session verification", nil)
		}
		matches, err := store.CheckoutSessionMatches(ctx, intentID, event.AccountID, event.Provider, sessionID)
		if err != nil || !matches {
			return "", err
		}
		if event.Type == BillingEventSubscriptionCreated || event.Subscription == nil {
			return event.AccountID, nil
		}
	}
	store, ok := s.store.(interface {
		GetBillingSubscriptionByProvider(context.Context, string, string) (*CommerceSubscription, error)
	})
	if !ok {
		return "", newConfigError("Paddle requires a subscription lookup", nil)
	}
	subscription, err := store.GetBillingSubscriptionByProvider(ctx, event.Provider, event.Subscription.ProviderSubscriptionID)
	if err != nil || subscription == nil {
		return "", err
	}
	if event.AccountID != "" && event.AccountID != subscription.AccountID {
		return "", NewError("Paddle subscription belongs to another account", ErrorOptions{Code: ErrorCodeBilling, Category: ErrorCategoryConflict})
	}
	return subscription.AccountID, nil
}

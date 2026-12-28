// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package paddle

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"regexp"
	"strings"
	"time"

	notification "github.com/PaddleHQ/paddle-go-sdk/v6/pkg/paddlenotification"
	bursar "github.com/Zonastery/bursar/golang/v3"
)

type envelope struct {
	ID         string          `json:"event_id"`
	Type       string          `json:"event_type"`
	OccurredAt time.Time       `json:"occurred_at"`
	Data       json.RawMessage `json:"data"`
}

// HandleWebhook verifies the original bytes with Paddle's timestamp-checked
// verifier, then maps the authenticated payload. Commerce sends the resulting
// event to BillingService, which verifies account ownership before claiming it.
func (p *Provider) HandleWebhook(_ context.Context, request bursar.WebhookRequest) (bursar.WebhookResult, error) {
	var empty bursar.WebhookResult
	if p == nil || p.verifier == nil || len(request.RawBody) == 0 {
		return empty, webhookError("missing verifier or body")
	}
	var signatures []string
	for name, values := range request.Header {
		if strings.EqualFold(name, "Paddle-Signature") {
			signatures = append(signatures, values...)
		}
	}
	if len(signatures) != 1 {
		return empty, webhookError("expected one Paddle-Signature header")
	}
	if !p.verify(signatures[0], request.RawBody) {
		return empty, webhookError("invalid signature or timestamp")
	}
	var env envelope
	if json.Unmarshal(request.RawBody, &env) != nil || !validID(env.ID, "evt_") || !text(env.Type) || env.OccurredAt.IsZero() || len(env.Data) == 0 || env.Data[0] != '{' {
		return empty, webhookError("invalid notification envelope")
	}
	event, err := env.mapEvent()
	if err != nil {
		return empty, err
	}
	if event != nil {
		if err := event.Validate(); err != nil {
			return empty, webhookError("invalid normalized event")
		}
		event.RawPayload = bytes.Clone(request.RawBody)
	}
	return bursar.WebhookResult{Received: true, Provider: ProviderName, EventID: env.ID, EventType: env.Type, Event: event}, nil
}

var (
	signatureTime = regexp.MustCompile("^ts=[1-9][0-9]*$")
	signatureMAC  = regexp.MustCompile("^h1=[a-f0-9]{64}$")
)

// Paddle can sign with both secrets during rotation. Validate the whole
// header first, then let the SDK verify each digest against the same raw body.
func (p *Provider) verify(header string, raw []byte) bool {
	var timestamp string
	var digests []string
	for field := range strings.SplitSeq(header, ";") {
		part := strings.TrimSpace(field)
		switch {
		case timestamp == "" && signatureTime.MatchString(part):
			timestamp = part
		case signatureMAC.MatchString(part):
			digests = append(digests, part)
		default:
			return false
		}
	}
	if timestamp == "" {
		return false
	}
	for _, digest := range digests {
		req := &http.Request{
			Header: http.Header{"Paddle-Signature": {timestamp + ";" + digest}},
			Body:   io.NopCloser(bytes.NewReader(raw)),
		}
		ok, err := p.verifier.Verify(req)
		if err != nil {
			return false
		}
		if ok {
			return true
		}
	}
	return false
}

var subscriptionTypes = map[string]bursar.BillingEventType{
	"subscription.created":   bursar.BillingEventSubscriptionCreated,
	"subscription.activated": bursar.BillingEventSubscriptionActivated,
	"subscription.trialing":  bursar.BillingEventSubscriptionUpdated,
	"subscription.updated":   bursar.BillingEventSubscriptionUpdated,
	"subscription.past_due":  bursar.BillingEventSubscriptionUpdated,
	"subscription.paused":    bursar.BillingEventSubscriptionPaused,
	"subscription.resumed":   bursar.BillingEventSubscriptionResumed,
	"subscription.canceled":  bursar.BillingEventSubscriptionCanceled,
}

func (env envelope) mapEvent() (*bursar.BillingEvent, error) {
	event := &bursar.BillingEvent{Provider: ProviderName, EventID: env.ID, OccurredAt: env.OccurredAt.UTC()}
	switch env.Type {
	case "transaction.completed", "transaction.payment_failed", "transaction.canceled":
		var data notification.TransactionNotification
		if json.Unmarshal(env.Data, &data) != nil {
			return nil, webhookError("invalid transaction")
		}
		return env.transaction(event, data)
	case "adjustment.created", "adjustment.updated":
		var data notification.AdjustmentNotification
		if json.Unmarshal(env.Data, &data) != nil {
			return nil, webhookError("invalid adjustment")
		}
		return env.adjustment(event, data)
	default:
		kind, ok := subscriptionTypes[env.Type]
		if !ok {
			return nil, nil
		}
		var data notification.SubscriptionCreatedNotification
		if json.Unmarshal(env.Data, &data) != nil {
			return nil, webhookError("invalid subscription")
		}
		event.Type = kind
		return subscriptionEvent(event, data)
	}
}

// Paddle copies checkout custom_data to subscriptions and later transactions.
// Use it only on the originating transaction and subscription.created. The ID
// used for the durable checkout match must come from the event's own fields.
func bindCheckout(event *bursar.BillingEvent, custom notification.CustomData, transactionID string) error {
	accountID, _ := custom["bursar_account_id"].(string)
	intentID, _ := custom["checkout_intent_id"].(string)
	if !validID(transactionID, "txn_") || !text(accountID, intentID) {
		return webhookError("missing checkout identity")
	}
	event.AccountID = accountID
	event.Metadata = map[string]any{"paddle_transaction_id": transactionID}
	for k, v := range custom {
		if s, ok := v.(string); ok && k != "auto_recharge_attempt_id" && k != "paddle_transaction_id" && k != "__proto__" {
			event.Metadata[k] = s
		}
	}
	return nil
}

func (env envelope) transaction(event *bursar.BillingEvent, data notification.TransactionNotification) (*bursar.BillingEvent, error) {
	switch data.Origin {
	case "api":
		if err := bindCheckout(event, data.CustomData, data.ID); err != nil {
			return nil, err
		}
	case "subscription_recurring", "subscription_charge", "subscription_update", "subscription_payment_method_change":
		if env.Type == "transaction.canceled" {
			return nil, nil
		}
	default:
		// In particular, an origin=web transaction can be created by Paddle.js.
		return nil, nil
	}
	customerID := value(data.CustomerID)
	if customerID != "" {
		event.Customer = &bursar.BillingCustomer{ProviderCustomerID: customerID}
	}
	if env.Type == "transaction.canceled" {
		event.Type = bursar.BillingEventCheckoutExpired
		return event, nil
	}
	completed := env.Type == "transaction.completed"
	if !validID(data.ID, "txn_") || completed && data.Status != "completed" {
		return nil, webhookError("invalid transaction identity or status")
	}
	regular := data.Origin == "api" || data.Origin == "subscription_recurring"
	recurring := data.Origin != "api"
	var refs *bursar.ProviderRef
	if regular {
		if len(data.Items) != 1 || !validID(data.Items[0].Price.ID, "pri_") {
			return nil, webhookError("expected exactly one catalog price")
		}
		refs = &bursar.ProviderRef{PriceID: data.Items[0].Price.ID}
		recurring = recurring || data.Items[0].Price.BillingCycle != nil
	}
	subID := value(data.SubscriptionID)
	if subID == "" && (data.Origin != "api" || completed && recurring) {
		return nil, webhookError("missing subscription identity")
	}
	totals := data.Details.Totals
	total, okTotal := minor(totals.Total)
	tax, okTax := minor(totals.Tax)
	if !okTotal || !okTax || tax > total || totals.CurrencyCode != "" && totals.CurrencyCode != data.CurrencyCode {
		return nil, webhookError("invalid transaction totals")
	}
	payment := &bursar.BillingPayment{
		ProviderPaymentID: data.ID, Provider: ProviderName, AccountID: event.AccountID,
		CustomerID: customerID, SubscriptionID: subID, AmountMinor: total - tax, TaxMinor: tax, Currency: string(data.CurrencyCode),
		Purpose: "credit_topup", Status: "succeeded", Refs: refs,
	}
	event.Payment = payment
	event.Type = bursar.BillingEventPaymentSucceeded
	if !completed {
		payment.Status = "failed"
		event.Type = bursar.BillingEventPaymentFailed
	}
	if recurring || subID != "" {
		payment.Purpose = "subscription"
	}
	if subID != "" {
		// Prorations, one-off charges and zero-value trial receipts must
		// never trigger a subscription cycle grant.
		cycle := regular && total > 0
		sub := &bursar.BillingSubscription{
			ProviderSubscriptionID: subID, Provider: ProviderName, AccountID: event.AccountID,
			CustomerID: customerID, Refs: refs, CyclePayment: &cycle,
		}
		if cycle {
			if err := setPeriod(sub, data.BillingPeriod); err != nil {
				return nil, err
			}
		}
		event.Subscription = sub
	}
	return event, nil
}

func subscriptionEvent(event *bursar.BillingEvent, data notification.SubscriptionCreatedNotification) (*bursar.BillingEvent, error) {
	if event.Type == bursar.BillingEventSubscriptionCreated {
		if err := bindCheckout(event, data.CustomData, data.TransactionID); err != nil {
			return nil, err
		}
	}
	if len(data.Items) != 1 || !validID(data.Items[0].Price.ID, "pri_") || data.Status == "" || data.BillingCycle.Interval == "" || !validID(data.ID, "sub_") {
		return nil, webhookError("invalid subscription price, status, or billing cycle")
	}
	if data.CustomerID != "" {
		event.Customer = &bursar.BillingCustomer{ProviderCustomerID: data.CustomerID}
	}
	sub := &bursar.BillingSubscription{
		ProviderSubscriptionID: data.ID, Provider: ProviderName, AccountID: event.AccountID,
		CustomerID: data.CustomerID, Status: string(data.Status), Refs: &bursar.ProviderRef{PriceID: data.Items[0].Price.ID},
		Interval: string(data.BillingCycle.Interval), IntervalCount: data.BillingCycle.Frequency,
		CancelAtPeriodEnd: new(false),
	}
	if err := setPeriod(sub, data.CurrentBillingPeriod); err != nil {
		return nil, err
	}
	if sub.Status == "trialing" {
		sub.TrialEnd = sub.PeriodEnd
	}
	if change := data.ScheduledChange; change != nil && change.Action == "cancel" {
		when, err := time.Parse(time.RFC3339Nano, change.EffectiveAt)
		if err != nil {
			return nil, webhookError("invalid cancellation date")
		}
		sub.CancelAtPeriodEnd = new(true)
		sub.CancelAt = new(when.UTC())
	}
	if data.CanceledAt != nil {
		when, err := time.Parse(time.RFC3339Nano, *data.CanceledAt)
		if err != nil {
			return nil, webhookError("invalid end date")
		}
		sub.EndedAt = new(when.UTC())
	}
	event.Subscription = sub
	return event, nil
}

func setPeriod(sub *bursar.BillingSubscription, period *notification.TimePeriod) error {
	if period == nil {
		return nil
	}
	start, errStart := time.Parse(time.RFC3339Nano, period.StartsAt)
	end, errEnd := time.Parse(time.RFC3339Nano, period.EndsAt)
	if errStart != nil || errEnd != nil || !start.Before(end) {
		return webhookError("invalid billing period")
	}
	sub.PeriodStart, sub.PeriodEnd = new(start.UTC()), new(end.UTC())
	return nil
}

func (env envelope) adjustment(event *bursar.BillingEvent, data notification.AdjustmentNotification) (*bursar.BillingEvent, error) {
	switch data.Action {
	case "refund":
		amount, ok := minor(data.Totals.Total)
		if !ok || amount == 0 {
			return nil, webhookError("invalid refund amount")
		}
		event.Type = bursar.BillingEventRefundCreated
		if env.Type == "adjustment.updated" {
			event.Type = bursar.BillingEventRefundUpdated
		}
		refund := &bursar.BillingRefund{Provider: ProviderName, ProviderRefundID: data.ID, ProviderPaymentID: data.TransactionID, AmountMinor: amount, Currency: string(data.CurrencyCode), Reason: data.Reason}
		switch data.Status {
		case "pending_approval":
			refund.Status = "pending"
		case "approved":
			refund.Status = "succeeded"
		case "rejected":
			refund.Status = "failed"
			event.Type = bursar.BillingEventRefundFailed
		default:
			return nil, webhookError("unsupported refund status")
		}
		event.Refund = refund
	case "chargeback", "chargeback_warning", "chargeback_reverse", "chargeback_warning_reverse":
		// A reversal receives a different adjustment ID. Use the common
		// transaction to update the original dispute.
		status := "lost"
		event.Type = bursar.BillingEventDisputeClosed
		if data.Status == "reversed" || strings.HasSuffix(string(data.Action), "_reverse") {
			status = "won"
		} else if data.Action == "chargeback_warning" {
			status = "needs_response"
			event.Type = bursar.BillingEventDisputeCreated
		}
		event.Dispute = &bursar.BillingDispute{Provider: ProviderName, ProviderDisputeID: data.TransactionID, ProviderPaymentID: data.TransactionID, Status: status, Reason: data.Reason}
	default:
		return nil, nil
	}
	if !validID(data.TransactionID, "txn_") || data.Status == "" {
		return nil, webhookError("missing adjustment transaction or status")
	}
	if data.CustomerID != "" {
		event.Customer = &bursar.BillingCustomer{ProviderCustomerID: data.CustomerID}
	}
	return event, nil
}

func value(s *string) string {
	if s == nil {
		return ""
	}
	return *s
}

func webhookError(message string) *bursar.BursarError {
	return bursar.NewError("Paddle webhook: "+message, bursar.ErrorOptions{Code: bursar.ErrorCodeProviderResponseInvalid, Category: bursar.ErrorCategoryInvalidRequest})
}

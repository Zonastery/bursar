// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package stripe

import (
	"context"
	"encoding/json"
	"maps"
	"regexp"
	"strings"
	"time"

	bursar "github.com/Zonastery/bursar/golang/v3"
	stripego "github.com/stripe/stripe-go/v87"
)

var stripeCurrencyPattern = regexp.MustCompile(`^[A-Za-z]{3}$`)

type stripeWebhookResources interface {
	retrieveCheckout(context.Context, string) (*stripego.CheckoutSession, error)
	retrieveSubscription(context.Context, string) (*stripego.Subscription, error)
}

type stripeClientWebhookResources struct{ client *stripego.Client }

func (r stripeClientWebhookResources) retrieveCheckout(ctx context.Context, id string) (*stripego.CheckoutSession, error) {
	params := &stripego.CheckoutSessionRetrieveParams{}
	params.AddExpand("line_items")
	return r.client.V1CheckoutSessions.Retrieve(ctx, id, params)
}

func (r stripeClientWebhookResources) retrieveSubscription(ctx context.Context, id string) (*stripego.Subscription, error) {
	return r.client.V1Subscriptions.Retrieve(ctx, id, &stripego.SubscriptionRetrieveParams{})
}

func (p *Provider) mapStripeEvent(ctx context.Context, event stripego.Event, raw []byte) (*bursar.BillingEvent, error) {
	if p == nil || p.client == nil {
		return nil, stripeUninitializedError()
	}
	return mapStripeEvent(ctx, event, raw, stripeClientWebhookResources{client: p.client})
}

func mapStripeEvent(ctx context.Context, event stripego.Event, raw []byte, resources stripeWebhookResources) (*bursar.BillingEvent, error) {
	if strings.TrimSpace(event.ID) == "" {
		return nil, stripeWebhookMappingError("Stripe webhook event ID is required")
	}
	if event.Created < 0 {
		return nil, stripeWebhookMappingError("Stripe event.created must be a non-negative Unix timestamp")
	}
	result := &bursar.BillingEvent{
		EventID:    event.ID,
		Provider:   ProviderName,
		OccurredAt: time.Unix(event.Created, 0).UTC(),
	}

	switch event.Type {
	case "checkout.session.completed", "checkout.session.async_payment_succeeded", "checkout.session.async_payment_failed", "checkout.session.expired":
		var session stripego.CheckoutSession
		if err := stripeDecodeEventObject(event, &session); err != nil {
			return nil, err
		}
		if event.Type == "checkout.session.completed" && session.PaymentStatus == stripego.CheckoutSessionPaymentStatusUnpaid {
			return nil, nil
		}
		metadata := session.Metadata
		accountID := strings.TrimSpace(session.ClientReferenceID)
		if accountID == "" {
			accountID = strings.TrimSpace(metadata["bursar_account_id"])
		}
		result.AccountID = accountID
		result.Metadata = stripeMetadataAny(metadata)
		result.Customer = stripeCheckoutCustomer(&session, accountID, metadata)
		if event.Type == "checkout.session.expired" {
			result.Type = bursar.BillingEventCheckoutExpired
			break
		}
		if resources == nil {
			return nil, stripeWebhookMappingError("Stripe webhook resources are required for checkout events")
		}
		sessionID, err := stripeRequiredWebhookText(session.ID, "Stripe checkout session.id")
		if err != nil {
			return nil, err
		}
		expanded, err := resources.retrieveCheckout(ctx, sessionID)
		if err != nil {
			return nil, stripeWebhookResourceError("retrieve Stripe checkout session", err)
		}
		if expanded == nil {
			return nil, stripeWebhookMappingError("Stripe returned no checkout session")
		}
		failed := event.Type == "checkout.session.async_payment_failed"
		subscriptionID := stripeSubscriptionID(session.Subscription)
		fetchSubscription := subscriptionID != "" && (failed || session.Mode == stripego.CheckoutSessionModeSubscription)
		result.Type = bursar.BillingEventCheckoutCompleted
		if failed || !fetchSubscription {
			var paymentFields struct {
				AmountTotal *int64 `json:"amount_total"`
			}
			if err := json.Unmarshal(event.Data.Raw, &paymentFields); err != nil || paymentFields.AmountTotal == nil {
				return nil, stripeWebhookMappingError("Stripe checkout session.amount_total is required")
			}
			status := "succeeded"
			result.Type = bursar.BillingEventPaymentSucceeded
			if failed {
				status = "failed"
				result.Type = bursar.BillingEventPaymentFailed
			}
			result.Payment, err = stripeCheckoutPayment(&session, expanded, status, accountID, metadata)
			if err != nil {
				return nil, err
			}
		}
		if fetchSubscription {
			providerSubscription, err := resources.retrieveSubscription(ctx, subscriptionID)
			if err != nil {
				return nil, stripeWebhookResourceError("retrieve Stripe checkout subscription", err)
			}
			result.Subscription, err = stripeSubscriptionInfo(providerSubscription, accountID)
			if err != nil {
				return nil, err
			}
		}

	case "customer.subscription.created", "customer.subscription.paused", "customer.subscription.resumed", "customer.subscription.trial_will_end", "customer.subscription.updated", "customer.subscription.deleted":
		var subscription stripego.Subscription
		if err := stripeDecodeEventObject(event, &subscription); err != nil {
			return nil, err
		}
		accountID := strings.TrimSpace(subscription.Metadata["bursar_account_id"])
		info, err := stripeSubscriptionInfo(&subscription, accountID)
		if err != nil {
			return nil, err
		}
		result.Type = bursar.BillingEventSubscriptionUpdated
		switch event.Type {
		case "customer.subscription.created":
			result.Type = bursar.BillingEventSubscriptionCreated
		case "customer.subscription.paused":
			result.Type = bursar.BillingEventSubscriptionPaused
		case "customer.subscription.resumed":
			result.Type = bursar.BillingEventSubscriptionResumed
		case "customer.subscription.trial_will_end":
			result.Type = bursar.BillingEventSubscriptionTrialWillEnd
		case "customer.subscription.updated":
			if subscription.Status == stripego.SubscriptionStatusCanceled {
				result.Type = bursar.BillingEventSubscriptionCanceled
			} else if subscription.CancelAtPeriodEnd {
				result.Type = bursar.BillingEventSubscriptionCancellationScheduled
			}
		case "customer.subscription.deleted":
			result.Type = bursar.BillingEventSubscriptionCanceled
			info.Status = "canceled"
			if info.EndedAt == nil {
				info.EndedAt = new(result.OccurredAt)
			}
		}
		result.AccountID = accountID
		result.Metadata = stripeMetadataAny(subscription.Metadata)
		result.Customer = stripeCustomerInfo(stripeCustomerID(subscription.Customer), "", accountID, subscription.Metadata)
		result.Subscription = info

	case "payment_intent.succeeded", "payment_intent.payment_failed", "payment_intent.canceled":
		var intent stripego.PaymentIntent
		if err := stripeDecodeEventObject(event, &intent); err != nil {
			return nil, err
		}
		if strings.TrimSpace(intent.Metadata["auto_recharge_attempt_id"]) == "" {
			return nil, nil
		}
		paymentID, err := stripeRequiredWebhookText(intent.ID, "Stripe payment intent.id")
		if err != nil {
			return nil, err
		}
		amount, err := stripeMinorUnits(intent.Amount, "Stripe payment intent.amount", false)
		if err != nil {
			return nil, err
		}
		currency, err := stripeCurrency(string(intent.Currency), "Stripe payment intent.currency")
		if err != nil {
			return nil, err
		}
		status := "failed"
		result.Type = bursar.BillingEventPaymentFailed
		if event.Type == "payment_intent.succeeded" {
			status, result.Type = "succeeded", bursar.BillingEventPaymentSucceeded
		} else if event.Type == "payment_intent.canceled" {
			status = "canceled"
		}
		accountID := strings.TrimSpace(intent.Metadata["bursar_account_id"])
		result.Payment = &bursar.BillingPayment{
			ProviderPaymentID: paymentID,

			Provider:    ProviderName,
			AccountID:   accountID,
			CustomerID:  stripeCustomerID(intent.Customer),
			Status:      status,
			Currency:    currency,
			AmountMinor: amount,
			Purpose:     "credit_topup",
			Refs: &bursar.ProviderRef{
				ProductID: strings.TrimSpace(intent.Metadata["product_id"]),
				PriceID:   strings.TrimSpace(intent.Metadata["price_id"]),
			},
			Metadata: stripeMetadataAny(intent.Metadata),
		}
		result.AccountID = accountID
		result.Metadata = stripeMetadataAny(intent.Metadata)

	case "charge.dispute.created", "charge.dispute.updated", "charge.dispute.closed":
		var dispute stripego.Dispute
		if err := stripeDecodeEventObject(event, &dispute); err != nil {
			return nil, err
		}
		disputeID, err := stripeRequiredWebhookText(dispute.ID, "Stripe dispute.id")
		if err != nil {
			return nil, err
		}
		paymentID := stripePaymentIntentID(dispute.PaymentIntent)
		if paymentID == "" {
			paymentID = stripeChargeID(dispute.Charge)
		}
		paymentID, err = stripeRequiredWebhookText(paymentID, "Stripe dispute payment identifier")
		if err != nil {
			return nil, err
		}
		status, err := stripeDisputeStatus(string(dispute.Status))
		if err != nil {
			return nil, err
		}
		result.AccountID = strings.TrimSpace(dispute.Metadata["bursar_account_id"])
		result.Dispute = &bursar.BillingDispute{
			ProviderDisputeID: disputeID,
			ProviderPaymentID: paymentID,

			Provider: ProviderName,

			Status:   status,
			Reason:   string(dispute.Reason),
			Metadata: stripeMetadataAny(dispute.Metadata),
		}
		result.Type = bursar.BillingEventDisputeCreated
		if event.Type == "charge.dispute.closed" {
			result.Type = bursar.BillingEventDisputeClosed
		}
		result.Metadata = stripeMetadataAny(dispute.Metadata)

	case "invoice.paid", "invoice.payment_failed":
		var invoice stripego.Invoice
		if err := stripeDecodeEventObject(event, &invoice); err != nil {
			return nil, err
		}
		subscriptionID := stripeInvoiceSubscriptionID(&invoice)
		if subscriptionID == "" {
			return nil, nil
		}
		if resources == nil {
			return nil, stripeWebhookMappingError("Stripe webhook resources are required for invoice events")
		}
		providerSubscription, err := resources.retrieveSubscription(ctx, subscriptionID)
		if err != nil {
			return nil, stripeWebhookResourceError("retrieve Stripe invoice subscription", err)
		}
		metadata := stripeInvoiceMetadata(&invoice, providerSubscription)
		accountID := strings.TrimSpace(metadata["bursar_account_id"])
		if accountID == "" && providerSubscription != nil {
			accountID = strings.TrimSpace(providerSubscription.Metadata["bursar_account_id"])
		}
		subscription, err := stripeSubscriptionInfo(providerSubscription, accountID)
		if err != nil {
			return nil, err
		}
		result.AccountID = accountID
		result.Metadata = stripeMetadataAny(metadata)
		result.Customer = stripeCustomerInfo(stripeCustomerID(invoice.Customer), "", accountID, metadata)
		result.Subscription = subscription
		if event.Type == "invoice.paid" {
			var rawInvoice map[string]json.RawMessage
			if err := json.Unmarshal(event.Data.Raw, &rawInvoice); err != nil {
				return nil, stripeWebhookMappingCause("invalid Stripe invoice object", err)
			}
			if reason, present := rawInvoice["billing_reason"]; present {
				var value string
				_ = json.Unmarshal(reason, &value)
				cycle := value == "subscription_create" || value == "subscription_cycle"
				subscription.CyclePayment = &cycle
			}
			invoiceID, err := stripeRequiredWebhookText(invoice.ID, "Stripe invoice.id")
			if err != nil {
				return nil, err
			}
			amountPaid, err := stripeMinorUnits(invoice.AmountPaid, "Stripe invoice.amount_paid", false)
			if err != nil {
				return nil, err
			}
			amountDue, err := stripeMinorUnits(invoice.AmountDue, "Stripe invoice.amount_due", false)
			if err != nil {
				return nil, err
			}
			currency, err := stripeCurrency(string(invoice.Currency), "Stripe invoice.currency")
			if err != nil {
				return nil, err
			}
			periodStart, periodEnd := stripeInvoicePeriods(&invoice, subscription)
			subscription.PeriodStart = periodStart
			subscription.PeriodEnd = periodEnd
			result.Type = bursar.BillingEventInvoicePaid
			result.Invoice = &bursar.BillingInvoice{
				ProviderInvoiceID: invoiceID,

				Provider:         ProviderName,
				AccountID:        accountID,
				SubscriptionID:   subscriptionID,
				CustomerID:       stripeCustomerID(invoice.Customer),
				Status:           "paid",
				Currency:         currency,
				AmountPaidMinor:  amountPaid,
				AmountDueMinor:   amountDue,
				PeriodStart:      periodStart,
				PeriodEnd:        periodEnd,
				HostedInvoiceURL: strings.TrimSpace(invoice.HostedInvoiceURL),
				Metadata:         stripeMetadataAny(metadata),
			}
			break
		}
		paymentID := stripeInvoicePaymentID(&invoice)
		amount, err := stripeMinorUnits(invoice.Subtotal, "Stripe invoice.subtotal", false)
		if err != nil {
			return nil, err
		}
		tax, err := stripeInvoiceTaxMinor(&invoice)
		if err != nil {
			return nil, err
		}
		currency, err := stripeCurrency(string(invoice.Currency), "Stripe invoice.currency")
		if err != nil {
			return nil, err
		}
		result.Type = bursar.BillingEventPaymentFailed
		result.Payment = &bursar.BillingPayment{
			ProviderPaymentID: paymentID,

			Provider:       ProviderName,
			AccountID:      accountID,
			CustomerID:     stripeCustomerID(invoice.Customer),
			SubscriptionID: subscriptionID,
			InvoiceID:      strings.TrimSpace(invoice.ID),
			Status:         "failed",
			Currency:       currency,
			AmountMinor:    amount,
			TaxMinor:       tax,
			Purpose:        "subscription",
			Refs:           subscription.Refs,
			Metadata:       stripeMetadataAny(metadata),
		}

	case "refund.created", "refund.updated", "refund.failed":
		var refund stripego.Refund
		if err := stripeDecodeEventObject(event, &refund); err != nil {
			return nil, err
		}
		refundID, err := stripeRequiredWebhookText(refund.ID, "Stripe refund.id")
		if err != nil {
			return nil, err
		}
		paymentID, err := stripeRequiredWebhookText(stripePaymentIntentID(refund.PaymentIntent), "Stripe refund.payment_intent")
		if err != nil {
			return nil, err
		}
		amount, err := stripeMinorUnits(refund.Amount, "Stripe refund.amount", true)
		if err != nil {
			return nil, err
		}
		currency, err := stripeCurrency(string(refund.Currency), "Stripe refund.currency")
		if err != nil {
			return nil, err
		}
		status := string(refund.Status)
		switch status {
		case "succeeded", "failed", "canceled":
		default:
			status = "pending"
		}
		result.AccountID = strings.TrimSpace(refund.Metadata["bursar_account_id"])
		result.Refund = &bursar.BillingRefund{
			ProviderRefundID:  refundID,
			ProviderPaymentID: paymentID,

			Provider: ProviderName,

			Status:      status,
			Currency:    currency,
			AmountMinor: amount,
			Reason:      string(refund.Reason),
			Metadata:    stripeMetadataAny(refund.Metadata),
		}
		result.Type = bursar.BillingEventType(event.Type)
		if event.Type == "refund.failed" {
			result.Refund.Status = "failed"
		}
		result.Metadata = stripeMetadataAny(refund.Metadata)
	default:
		return nil, nil
	}
	return stripeFinalizeEvent(result, raw)
}

func stripeFinalizeEvent(result *bursar.BillingEvent, raw []byte) (*bursar.BillingEvent, error) {
	result.RawPayload = append(json.RawMessage(nil), raw...)
	if err := result.Validate(); err != nil {
		return nil, stripeWebhookMappingCause("invalid normalized Stripe webhook", err)
	}
	return result, nil
}

func stripeDecodeEventObject(event stripego.Event, target any) error {
	if event.Data == nil || len(event.Data.Raw) == 0 {
		return stripeWebhookMappingError("Stripe webhook has no event object")
	}
	if err := json.Unmarshal(event.Data.Raw, target); err != nil {
		return stripeWebhookMappingCause("decode Stripe webhook event object", err)
	}
	return nil
}

func stripeCheckoutCustomer(session *stripego.CheckoutSession, accountID string, metadata map[string]string) *bursar.BillingCustomer {
	if session == nil {
		return nil
	}
	customerID := stripeCustomerID(session.Customer)
	email := ""
	if session.Customer != nil && !session.Customer.Deleted {
		email = strings.TrimSpace(session.Customer.Email)
	}
	if email == "" && session.CustomerDetails != nil {
		email = strings.TrimSpace(session.CustomerDetails.Email)
	}
	return stripeCustomerInfo(customerID, email, accountID, metadata)
}

func stripeCustomerInfo(customerID, email, accountID string, metadata map[string]string) *bursar.BillingCustomer {
	if customerID == "" && email == "" {
		return nil
	}
	return &bursar.BillingCustomer{
		ProviderCustomerID: customerID,

		AccountID: accountID,
		Email:     email,
		Metadata:  stripeMetadataAny(metadata),
	}
}

func stripeCheckoutPayment(session, expanded *stripego.CheckoutSession, status, accountID string, metadata map[string]string) (*bursar.BillingPayment, error) {
	if session == nil || expanded == nil {
		return nil, stripeWebhookMappingError("Stripe checkout session is required")
	}
	if expanded.LineItems != nil && (expanded.LineItems.HasMore || len(expanded.LineItems.Data) > 1) {
		return nil, stripeWebhookMappingError("Stripe checkout must contain at most one line item")
	}
	if session.TotalDetails != nil && session.TotalDetails.AmountShipping != 0 {
		return nil, stripeWebhookMappingError("Stripe checkout shipping charges are not supported")
	}
	successfulTopup := status == "succeeded" && session.Mode == stripego.CheckoutSessionModePayment
	if successfulTopup && session.TotalDetails != nil && session.TotalDetails.AmountDiscount != 0 {
		return nil, stripeWebhookMappingError("Stripe checkout discounts are not supported for top-ups")
	}
	if successfulTopup && (expanded.LineItems == nil || len(expanded.LineItems.Data) != 1 || expanded.LineItems.Data[0] == nil || expanded.LineItems.Data[0].Price == nil || strings.TrimSpace(expanded.LineItems.Data[0].Price.ID) == "") {
		return nil, stripeWebhookMappingError("Stripe successful top-up requires one expanded line item with a price ID")
	}
	paymentID := stripePaymentIntentID(session.PaymentIntent)
	if paymentID == "" {
		paymentID = strings.TrimSpace(session.ID)
	}
	paymentID, err := stripeRequiredWebhookText(paymentID, "Stripe checkout session payment identifier")
	if err != nil {
		return nil, err
	}
	tax := int64(0)
	if session.TotalDetails != nil {
		tax = session.TotalDetails.AmountTax
	}
	if _, err := stripeMinorUnits(tax, "Stripe checkout session.total_details.amount_tax", false); err != nil {
		return nil, err
	}
	if _, err := stripeMinorUnits(session.AmountTotal, "Stripe checkout session.amount_total", false); err != nil {
		return nil, err
	}
	if tax > session.AmountTotal {
		return nil, stripeWebhookMappingError("Stripe checkout tax must not exceed amount_total")
	}
	amount := session.AmountTotal - tax
	currency, err := stripeCurrency(string(session.Currency), "Stripe checkout session.currency")
	if err != nil {
		return nil, err
	}
	purpose := "credit_topup"
	if session.Mode == stripego.CheckoutSessionModeSubscription {
		purpose = "subscription"
	}
	payment := &bursar.BillingPayment{
		ProviderPaymentID: paymentID,

		Provider:       ProviderName,
		AccountID:      accountID,
		CustomerID:     stripeCustomerID(session.Customer),
		SubscriptionID: stripeSubscriptionID(session.Subscription),
		Status:         status,
		Currency:       currency,
		AmountMinor:    amount,
		TaxMinor:       tax,
		Purpose:        purpose,
		Metadata:       stripeMetadataAny(metadata),
	}
	if expanded.LineItems != nil && len(expanded.LineItems.Data) > 0 && expanded.LineItems.Data[0] != nil && expanded.LineItems.Data[0].Price != nil {
		price := expanded.LineItems.Data[0].Price
		payment.Refs = &bursar.ProviderRef{PriceID: strings.TrimSpace(price.ID)}
		if price.Product != nil {
			payment.Refs.ProductID = strings.TrimSpace(price.Product.ID)
		}
	}
	return payment, nil
}

func stripeSubscriptionInfo(subscription *stripego.Subscription, accountID string) (*bursar.BillingSubscription, error) {
	if subscription == nil {
		return nil, stripeWebhookMappingError("Stripe subscription is required")
	}
	subscriptionID, err := stripeRequiredWebhookText(subscription.ID, "Stripe subscription.id")
	if err != nil {
		return nil, err
	}
	status, err := stripeRequiredWebhookText(string(subscription.Status), "Stripe subscription.status")
	if err != nil {
		return nil, err
	}
	if accountID == "" {
		accountID = strings.TrimSpace(subscription.Metadata["bursar_account_id"])
	}
	info := &bursar.BillingSubscription{
		ProviderSubscriptionID: subscriptionID,

		Provider:          ProviderName,
		AccountID:         accountID,
		CustomerID:        stripeCustomerID(subscription.Customer),
		Status:            status,
		CancelAtPeriodEnd: new(subscription.CancelAtPeriodEnd),

		TrialEnd:   stripeUnixPointer(subscription.TrialEnd),
		CancelAt:   stripeUnixPointer(subscription.CancelAt),
		CanceledAt: stripeUnixPointer(subscription.CanceledAt),
		EndedAt:    stripeUnixPointer(subscription.EndedAt),
		Metadata:   stripeMetadataAny(subscription.Metadata),
	}
	if subscription.Items != nil && len(subscription.Items.Data) > 0 && subscription.Items.Data[0] != nil {
		item := subscription.Items.Data[0]
		info.PeriodStart = stripeUnixPointer(item.CurrentPeriodStart)
		info.PeriodEnd = stripeUnixPointer(item.CurrentPeriodEnd)

		if item.Price != nil {
			refs := &bursar.ProviderRef{PriceID: strings.TrimSpace(item.Price.ID)}
			if item.Price.Product != nil {
				refs.ProductID = strings.TrimSpace(item.Price.Product.ID)
			}
			info.Refs = refs
			if item.Price.Recurring != nil {
				info.Interval = string(item.Price.Recurring.Interval)
				if item.Price.Recurring.IntervalCount > 0 && item.Price.Recurring.IntervalCount <= int64(^uint(0)>>1) {
					info.IntervalCount = int(item.Price.Recurring.IntervalCount)
				}
			}
		}
	}
	return info, nil
}

func stripeInvoiceSubscriptionID(invoice *stripego.Invoice) string {
	if invoice == nil || invoice.Parent == nil || invoice.Parent.SubscriptionDetails == nil {
		return ""
	}
	return stripeSubscriptionID(invoice.Parent.SubscriptionDetails.Subscription)
}

func stripeInvoiceMetadata(invoice *stripego.Invoice, subscription *stripego.Subscription) map[string]string {
	metadata := map[string]string{}
	if subscription != nil {
		maps.Copy(metadata, subscription.Metadata)
	}
	if invoice.Parent != nil && invoice.Parent.SubscriptionDetails != nil {
		maps.Copy(metadata, invoice.Parent.SubscriptionDetails.Metadata)
	}
	maps.Copy(metadata, invoice.Metadata)
	return metadata
}

func stripeInvoicePeriods(invoice *stripego.Invoice, subscription *bursar.BillingSubscription) (*time.Time, *time.Time) {
	start, end := subscription.PeriodStart, subscription.PeriodEnd
	if start == nil && invoice != nil {
		start = stripeUnixPointer(invoice.PeriodStart)
	}
	if end == nil && invoice != nil {
		end = stripeUnixPointer(invoice.PeriodEnd)
	}
	return start, end
}

func stripeInvoicePaymentID(invoice *stripego.Invoice) string {
	if invoice != nil && invoice.Payments != nil {
		for _, invoicePayment := range invoice.Payments.Data {
			if invoicePayment != nil && invoicePayment.Payment != nil {
				if id := stripePaymentIntentID(invoicePayment.Payment.PaymentIntent); id != "" {
					return id
				}
			}
		}
	}
	if invoice == nil {
		return ""
	}
	return strings.TrimSpace(invoice.ID)
}

func stripeInvoiceTaxMinor(invoice *stripego.Invoice) (int64, error) {
	var total int64
	if invoice == nil {
		return 0, stripeWebhookMappingError("Stripe invoice is required")
	}
	for _, tax := range invoice.TotalTaxes {
		if tax == nil || tax.Amount < 0 || tax.Amount > int64(^uint64(0)>>1)-total {
			return 0, stripeWebhookMappingError("Stripe invoice.total_taxes must contain non-negative safe integers")
		}
		total += tax.Amount
	}
	return total, nil
}

func stripeDisputeStatus(status string) (string, error) {
	switch status {
	case "needs_response", "warning_needs_response":
		return "needs_response", nil
	case "under_review", "warning_under_review":
		return "under_review", nil
	case "won", "prevented":
		return "won", nil
	case "lost":
		return "lost", nil
	case "warning_closed":
		return "closed", nil
	default:
		return "", stripeWebhookMappingError("unsupported Stripe dispute status: " + status)
	}
}

func stripeCustomerID(customer *stripego.Customer) string {
	if customer == nil {
		return ""
	}
	return strings.TrimSpace(customer.ID)
}

func stripeSubscriptionID(subscription *stripego.Subscription) string {
	if subscription == nil {
		return ""
	}
	return strings.TrimSpace(subscription.ID)
}

func stripePaymentIntentID(intent *stripego.PaymentIntent) string {
	if intent == nil {
		return ""
	}
	return strings.TrimSpace(intent.ID)
}

func stripeChargeID(charge *stripego.Charge) string {
	if charge == nil {
		return ""
	}
	return strings.TrimSpace(charge.ID)
}

func stripeUnixPointer(value int64) *time.Time {
	if value <= 0 {
		return nil
	}
	parsed := time.Unix(value, 0).UTC()
	return &parsed
}

func stripeMetadataAny(metadata map[string]string) map[string]any {
	if len(metadata) == 0 {
		return nil
	}
	result := make(map[string]any, len(metadata))
	for key, value := range metadata {
		result[key] = value
	}
	return result
}

func stripeRequiredWebhookText(value, field string) (string, error) {
	if strings.TrimSpace(value) == "" {
		return "", stripeWebhookMappingError(field + " must be a non-empty string")
	}
	return strings.TrimSpace(value), nil
}

func stripeMinorUnits(value int64, field string, positive bool) (int64, error) {
	minimum := int64(0)
	if positive {
		minimum = 1
	}
	if value < minimum {
		word := "non-negative"
		if positive {
			word = "positive"
		}
		return 0, stripeWebhookMappingError(field + " must be a " + word + " integer")
	}
	return value, nil
}

func stripeCurrency(value, field string) (string, error) {
	if !stripeCurrencyPattern.MatchString(value) {
		return "", stripeWebhookMappingError(field + " must be a three-letter currency code")
	}
	return strings.ToUpper(value), nil
}

func stripeWebhookMappingError(message string) *bursar.BursarError {
	return bursar.NewError(message, bursar.ErrorOptions{Code: bursar.ErrorCodeProviderResponseInvalid, Category: bursar.ErrorCategoryInvalidRequest})
}

func stripeWebhookMappingCause(message string, cause error) *bursar.BursarError {
	return bursar.NewError(message, bursar.ErrorOptions{Code: bursar.ErrorCodeProviderResponseInvalid, Category: bursar.ErrorCategoryInvalidRequest, Cause: cause})
}

func stripeWebhookResourceError(message string, cause error) *bursar.BursarError {
	return bursar.NewError(message, bursar.ErrorOptions{Code: bursar.ErrorCodeProviderResponseInvalid, Category: bursar.ErrorCategoryUnavailable, Retryable: true, Cause: cause})
}

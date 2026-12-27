// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package paddle

import (
	"context"
	"regexp"
	"strconv"
	"time"

	sdk "github.com/PaddleHQ/paddle-go-sdk/v6"
	bursar "github.com/Zonastery/bursar/golang/v3"
	"github.com/shopspring/decimal"
)

func (p *Provider) subscription(ctx context.Context, id string) (*sdk.Subscription, error) {
	if p == nil || p.client == nil || !validID(id, "sub_") {
		return nil, invalid("invalid subscription ID")
	}
	sub, err := p.client.GetSubscription(ctx, &sdk.GetSubscriptionRequest{SubscriptionID: id})
	if err != nil {
		return nil, requestError("get subscription", err, false)
	}
	if sub == nil || sub.ID != id {
		return nil, responseError("get subscription", false)
	}
	return sub, nil
}

// CancelSubscription schedules cancellation at the next billing period.
func (p *Provider) CancelSubscription(ctx context.Context, id, key string) error {
	if !text(key) {
		return invalid("cancellation requires an operation key")
	}
	sub, err := p.subscription(ctx, id)
	if err != nil {
		return err
	}
	if sub.Status == sdk.SubscriptionStatusCanceled {
		return nil
	}
	if sub.Status == sdk.SubscriptionStatusPaused {
		return invalid("cannot schedule cancellation of a paused subscription")
	}
	if sub.ScheduledChange != nil {
		if sub.ScheduledChange.Action == sdk.ScheduledChangeActionCancel {
			return nil
		}
		return invalid("cannot replace a different scheduled subscription change")
	}
	result, err := p.client.CancelSubscription(ctx, &sdk.CancelSubscriptionRequest{SubscriptionID: id, EffectiveFrom: new(sdk.EffectiveFromNextBillingPeriod)})
	if err != nil {
		return requestError("cancel subscription", err, true)
	}
	if result == nil || result.ID != id || result.ScheduledChange == nil || result.ScheduledChange.Action != sdk.ScheduledChangeActionCancel {
		return responseError("cancel subscription", true)
	}
	return nil
}

// ReactivateSubscription clears a scheduled cancellation only. Paddle cannot
// restore a subscription that has already ended.
func (p *Provider) ReactivateSubscription(ctx context.Context, id, key string) error {
	if !text(key) {
		return invalid("reactivation requires an operation key")
	}
	sub, err := p.subscription(ctx, id)
	if err != nil {
		return err
	}
	if sub.Status == sdk.SubscriptionStatusCanceled || sub.Status == sdk.SubscriptionStatusPaused {
		return invalid("cannot reactivate an ended or paused subscription")
	}
	if sub.ScheduledChange == nil {
		return nil
	}
	if sub.ScheduledChange.Action != sdk.ScheduledChangeActionCancel {
		return invalid("cannot clear an unrelated scheduled change")
	}
	result, err := p.client.UpdateSubscription(ctx, &sdk.UpdateSubscriptionRequest{SubscriptionID: id, ScheduledChange: sdk.NewNullPatchField[*sdk.SubscriptionScheduledChange]()})
	if err != nil {
		return requestError("reactivate subscription", err, true)
	}
	if result == nil || result.ID != id || result.ScheduledChange != nil {
		return responseError("reactivate subscription", true)
	}
	return nil
}

type planUpdate struct {
	item     sdk.SubscriptionUpdateItemFromCatalog
	mode     sdk.ProrationBillingMode
	failure  sdk.SubscriptionOnPaymentFailure
	metadata sdk.CustomData
}

// Paddle replaces the entire items array. Bursar offers represent a single
// price, so never remove unrepresented add-ons or change a seat count.
func (p *Provider) prepareUpdate(ctx context.Context, r bursar.ProviderPlanChangeRequest) (planUpdate, error) {
	var change planUpdate
	if r.EffectiveAt != "" && r.EffectiveAt != "immediately" {
		return change, bursar.NewError("Paddle does not support scheduled item replacement", bursar.ErrorOptions{Code: bursar.ErrorCodeProviderCapabilityNotSupported, Category: bursar.ErrorCategoryInvalidRequest})
	}
	if !validID(r.ProductID, "pri_") || r.Quantity != 1 {
		return change, invalid("plan changes require one price and quantity one")
	}
	change.item = sdk.SubscriptionUpdateItemFromCatalog{PriceID: r.ProductID, Quantity: 1}
	change.mode = sdk.ProrationBillingMode(r.ProrationBillingMode)
	switch change.mode {
	case "":
		change.mode = sdk.ProrationBillingModeProratedImmediately
	case sdk.ProrationBillingModeDoNotBill, sdk.ProrationBillingModeProratedImmediately, sdk.ProrationBillingModeFullImmediately:
	default:
		return change, invalid("unsupported proration mode")
	}
	change.failure = sdk.SubscriptionOnPaymentFailure(r.PaymentFailure)
	switch change.failure {
	case "":
		change.failure = sdk.SubscriptionOnPaymentFailurePreventChange
	case sdk.SubscriptionOnPaymentFailureApplyChange, sdk.SubscriptionOnPaymentFailurePreventChange:
	default:
		return change, invalid("unsupported payment failure policy")
	}
	sub, err := p.subscription(ctx, r.ProviderSubscriptionID)
	if err != nil {
		return change, err
	}
	if len(sub.Items) != 1 || sub.Items[0].Quantity != 1 || !sub.Items[0].Recurring {
		return change, invalid("plan changes require a single recurring subscription item with quantity one")
	}
	change.metadata = sub.CustomData
	if change.metadata == nil {
		change.metadata = make(sdk.CustomData)
	}
	for k, v := range r.Metadata {
		change.metadata[k] = v
	}
	return change, nil
}

// PreviewPlanChange asks Paddle to calculate proration, discounts and tax.
func (p *Provider) PreviewPlanChange(ctx context.Context, r bursar.ProviderPlanChangeRequest) (bursar.PlanChangePreview, error) {
	update, err := p.prepareUpdate(ctx, r)
	if err != nil {
		return bursar.PlanChangePreview{}, err
	}
	item := sdk.NewPreviewSubscriptionUpdateItemsSubscriptionUpdateItemFromCatalog(&update.item)
	preview, err := p.client.PreviewSubscriptionUpdate(ctx, &sdk.PreviewSubscriptionUpdateRequest{
		SubscriptionID:       r.ProviderSubscriptionID,
		Items:                sdk.NewPatchField([]sdk.PreviewSubscriptionUpdateItems{*item}),
		ProrationBillingMode: sdk.NewPatchField(update.mode),
		OnPaymentFailure:     sdk.NewPatchField(update.failure),
	})
	if err != nil {
		return bursar.PlanChangePreview{}, requestError("preview subscription", err, false)
	}
	return planPreview(preview)
}

// ChangePlan applies an immediate one-price replacement. Subscription state
// remains webhook-owned after the API accepts the update.
func (p *Provider) ChangePlan(ctx context.Context, r bursar.ProviderPlanChangeRequest) (bursar.ProviderPlanChangeResult, error) {
	var result bursar.ProviderPlanChangeResult
	if !text(r.IdempotencyKey) {
		return result, invalid("plan change requires an operation key")
	}
	update, err := p.prepareUpdate(ctx, r)
	if err != nil {
		return result, err
	}
	item := sdk.NewUpdateSubscriptionItemsSubscriptionUpdateItemFromCatalog(&update.item)
	request := &sdk.UpdateSubscriptionRequest{
		SubscriptionID:       r.ProviderSubscriptionID,
		Items:                sdk.NewPatchField([]sdk.UpdateSubscriptionItems{*item}),
		ProrationBillingMode: sdk.NewPatchField(update.mode),
		OnPaymentFailure:     sdk.NewPatchField(update.failure),
	}
	if len(r.Metadata) > 0 {
		request.CustomData = sdk.NewPatchField(update.metadata)
	}
	sub, err := p.client.UpdateSubscription(ctx, request)
	if err != nil {
		return result, requestError("update subscription", err, true)
	}
	if sub == nil || sub.ID != r.ProviderSubscriptionID || len(sub.Items) != 1 ||
		sub.Items[0].Price.ID != r.ProductID || sub.Items[0].Quantity != update.item.Quantity {
		return result, responseError("update subscription", true)
	}
	return result, nil
}

var (
	currencyPattern = regexp.MustCompile("^[A-Z]{3}$")
	minorPattern    = regexp.MustCompile("^[0-9]+$")
	ratePattern     = regexp.MustCompile("^(0([.][0-9]+)?|1([.]0+)?)$")
)

// Paddle encodes money as decimal strings of minor units. Stay within the
// shared SDK integer range and reject fractional or exponent notation.
func minor(value string) (int64, bool) {
	if !minorPattern.MatchString(value) {
		return 0, false
	}
	amount, err := strconv.ParseInt(value, 10, 54)
	return amount, err == nil
}

func planPreview(preview *sdk.SubscriptionPreview) (bursar.PlanChangePreview, error) {
	var quote bursar.PlanChangePreview
	bad := responseError("preview subscription", false)
	if preview == nil || !currencyPattern.MatchString(string(preview.CurrencyCode)) {
		return quote, bad
	}
	quote.Currency = string(preview.CurrencyCode)
	quote.EffectiveAt = time.Now().UTC()
	if preview.NextBilledAt != nil {
		date, err := time.Parse(time.RFC3339Nano, *preview.NextBilledAt)
		if err != nil {
			return quote, bad
		}
		quote.NextBillingDate = &date
	}
	recurring := preview.RecurringTransactionDetails.Totals
	amount, ok := minor(recurring.Total)
	if !ok || recurring.CurrencyCode != preview.CurrencyCode {
		return quote, bad
	}
	quote.RecurringAmount = new(decimal.NewFromInt(amount))
	quote.RecurringCurrency = quote.Currency
	txn := preview.ImmediateTransaction
	if txn == nil {
		quote.TaxAmount, quote.CustomerCredits = new(decimal.Zero), new(decimal.Zero)
		return quote, nil
	}
	start, err := time.Parse(time.RFC3339Nano, txn.BillingPeriod.StartsAt)
	if err != nil {
		return quote, bad
	}
	quote.EffectiveAt = start.UTC()
	totals := txn.Details.Totals
	total, okTotal := minor(totals.Total)
	grand, okGrand := minor(totals.GrandTotal)
	tax, okTax := minor(totals.GrandTotalTax)
	credit, okCredit := minor(totals.Credit)
	if !okTotal || !okGrand || !okTax || !okCredit || tax > grand || totals.CurrencyCode != preview.CurrencyCode {
		return quote, bad
	}
	quote.TotalAmount = decimal.NewFromInt(total)
	quote.SettlementAmount = decimal.NewFromInt(grand)
	quote.TaxAmount = new(decimal.NewFromInt(tax))
	quote.CustomerCredits = new(decimal.NewFromInt(credit))
	for _, line := range txn.Details.LineItems {
		unit, okUnit := minor(line.UnitTotals.Subtotal)
		subtotal, okSubtotal := minor(line.Totals.Subtotal)
		tax, okTax := minor(line.Totals.Tax)
		if !okUnit || !okSubtotal || !okTax || line.Quantity < 1 || line.PriceID == nil || !validID(*line.PriceID, "pri_") || !text(line.Product.Name) {
			return quote, bad
		}
		factor := decimal.NewFromInt(1)
		if line.Proration != nil {
			if !ratePattern.MatchString(line.Proration.Rate) {
				return quote, bad
			}
			factor, err = decimal.NewFromString(line.Proration.Rate)
			if err != nil {
				return quote, bad
			}
		}
		quote.LineItems = append(quote.LineItems, bursar.PlanChangeLineItem{
			ProductID: *line.PriceID, Name: line.Product.Name, Quantity: int64(line.Quantity),
			Currency: quote.Currency, UnitPrice: decimal.NewFromInt(unit), ProrationFactor: factor,
			Tax: decimal.NewFromInt(tax), Subtotal: decimal.NewFromInt(subtotal),
		})
	}
	return quote, nil
}

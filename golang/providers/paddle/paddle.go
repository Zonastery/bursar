// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

// Package paddle adapts the official Paddle Billing SDK to Bursar's
// framework-neutral payment contract. Register the provider as "paddle".
package paddle

import (
	"context"
	"errors"
	"math"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"time"

	sdk "github.com/PaddleHQ/paddle-go-sdk/v6"
	"github.com/PaddleHQ/paddle-go-sdk/v6/pkg/paddleerr"
	bursar "github.com/Zonastery/bursar/golang/v3"
)

// ProviderName is the stable provider key used by the catalog and event claims.
const ProviderName = "paddle"

// Options configures a reusable Paddle client. Test and sandbox both use the
// sandbox endpoint, retaining their distinct Bursar namespaces. CheckoutURL
// optionally supplies an approved Paddle.js page in place of the default
// payment link. Success and close behavior belong to that page.
type Options struct {
	APIKey        string
	WebhookSecret string
	Environment   bursar.ProviderEnvironment
	CheckoutURL   string
	HTTPClient    *http.Client
}

// Provider uses Paddle's official API client and raw-body webhook verifier.
type Provider struct {
	client      *sdk.SDK
	verifier    *sdk.WebhookVerifier
	environment bursar.ProviderEnvironment
	checkoutURL string
}

var (
	_ bursar.PaymentProvider                  = (*Provider)(nil)
	_ bursar.CheckoutStatusProvider           = (*Provider)(nil)
	_ bursar.CustomerProvider                 = (*Provider)(nil)
	_ bursar.CustomerPortalProvider           = (*Provider)(nil)
	_ bursar.SubscriptionPortalProvider       = (*Provider)(nil)
	_ bursar.UpdatePaymentMethodProvider      = (*Provider)(nil)
	_ bursar.PaymentMethodsProvider           = (*Provider)(nil)
	_ bursar.InvoiceProvider                  = (*Provider)(nil)
	_ bursar.SubscriptionCancellationProvider = (*Provider)(nil)
	_ bursar.SubscriptionReactivationProvider = (*Provider)(nil)
	_ bursar.PlanChangePreviewProvider        = (*Provider)(nil)
	_ bursar.PlanChangeProvider               = (*Provider)(nil)
)

// New constructs a provider. Production traffic requires an explicit live environment.
func New(options Options) (*Provider, error) {
	key, secret := strings.TrimSpace(options.APIKey), strings.TrimSpace(options.WebhookSecret)
	if key == "" || secret == "" {
		return nil, invalid("API key and webhook secret are required")
	}
	env := options.Environment
	if env == "" {
		env = bursar.ProviderEnvironmentTest
	}
	if env.Validate() != nil {
		return nil, invalid("invalid provider environment")
	}
	if options.CheckoutURL != "" && !validURL(options.CheckoutURL) {
		return nil, invalid("checkout page must be an HTTPS URL")
	}
	httpClient := options.HTTPClient
	if httpClient == nil {
		httpClient = &http.Client{Timeout: 60 * time.Second}
	}
	newClient := sdk.NewSandbox
	if env == bursar.ProviderEnvironmentLive {
		newClient = sdk.New
	}
	client, err := newClient(key, sdk.WithClient(httpClient))
	if err != nil {
		return nil, invalid("could not initialize the SDK")
	}
	return &Provider{client: client, verifier: sdk.NewWebhookVerifier(secret), environment: env, checkoutURL: options.CheckoutURL}, nil
}

// Name returns the catalog provider key.
func (*Provider) Name() string { return ProviderName }

// ProviderEnvironment returns the selected financial namespace.
func (p *Provider) ProviderEnvironment() bursar.ProviderEnvironment {
	if p == nil {
		return ""
	}
	return p.environment
}

// CreateCheckoutSession creates a single-item, automatically collected
// transaction. The commerce layer owns the durable dispatch claim. Paddle
// does not support generic HTTP idempotency keys.
func (p *Provider) CreateCheckoutSession(ctx context.Context, r bursar.CheckoutSessionRequest) (bursar.CheckoutSession, error) {
	var empty bursar.CheckoutSession
	if p == nil || p.client == nil || !text(r.AccountID, r.IdempotencyKey, r.SuccessURL, r.CancelURL) || !validID(r.ProductID, "pri_") ||
		(r.Mode != "payment" && r.Mode != "subscription") || (r.CustomerID != "" && !validID(r.CustomerID, "ctm_")) {
		return empty, invalid("invalid checkout request")
	}
	if r.Quantity < 1 || r.Quantity > math.MaxInt || r.Mode == "subscription" && r.Quantity != 1 {
		return empty, bursar.NewError("invalid Paddle checkout quantity", bursar.ErrorOptions{Code: bursar.ErrorCodeInvalidOfferQuantity, Category: bursar.ErrorCategoryInvalidRequest})
	}
	if _, err := bursar.CheckoutTrialDays(r, math.MaxInt); err != nil {
		return empty, err
	}
	// Trial terms live on Paddle prices, not transactions. Check the actual
	// price before dispatch to avoid silently changing the advertised terms.
	price, err := p.client.GetPrice(ctx, &sdk.GetPriceRequest{PriceID: r.ProductID})
	if err != nil {
		return empty, requestError("get price", err, false)
	}
	if price == nil || price.ID != r.ProductID || price.Status != sdk.StatusActive {
		return empty, responseError("get price", false)
	}
	if (price.BillingCycle != nil) != (r.Mode == "subscription") || (price.TrialPeriod == nil) != (r.Trial == nil) ||
		r.Trial != nil && (string(price.TrialPeriod.Interval) != r.Trial.Unit || price.TrialPeriod.Frequency != r.Trial.Count || price.TrialPeriod.UnitPrice != nil || len(price.TrialPeriod.UnitPriceOverrides) != 0) {
		return empty, invalid("price billing mode or trial does not match the catalog")
	}
	item := sdk.NewCreateTransactionItemsTransactionItemFromCatalog(&sdk.TransactionItemFromCatalog{PriceID: r.ProductID, Quantity: int(r.Quantity)})
	req := &sdk.CreateTransactionRequest{Items: []sdk.CreateTransactionItems{*item}, CollectionMode: new(sdk.CollectionModeAutomatic), CustomData: customData(r.Metadata)}
	req.CustomData["bursar_account_id"] = r.AccountID
	if r.CustomerID != "" {
		req.CustomerID = &r.CustomerID
	}
	if p.checkoutURL != "" {
		req.Checkout = &sdk.TransactionCheckout{URL: &p.checkoutURL}
	}
	txn, err := p.client.CreateTransaction(ctx, req)
	if err != nil {
		return empty, requestError("create transaction", err, true)
	}
	if txn == nil || !validID(txn.ID, "txn_") || txn.Checkout == nil || txn.Checkout.URL == nil || !validURL(*txn.Checkout.URL) ||
		(txn.CustomerID != nil && *txn.CustomerID != r.CustomerID) {
		return empty, responseError("create transaction", true)
	}
	return bursar.CheckoutSession{ID: txn.ID, URL: *txn.Checkout.URL, CustomerID: r.CustomerID}, nil
}

// GetCheckoutSessionStatus reports success only after Paddle finishes processing.
func (p *Provider) GetCheckoutSessionStatus(ctx context.Context, id string) (string, error) {
	if p == nil || p.client == nil || !validID(id, "txn_") {
		return "", invalid("invalid transaction ID")
	}
	txn, err := p.client.GetTransaction(ctx, &sdk.GetTransactionRequest{TransactionID: id})
	if err != nil {
		if api, ok := errors.AsType[*paddleerr.Error](err); ok && api.Status == http.StatusNotFound {
			return "", nil
		}
		return "", requestError("get transaction", err, false)
	}
	if txn == nil || txn.ID != id {
		return "", responseError("get transaction", false)
	}
	switch txn.Status {
	case sdk.TransactionStatusCompleted:
		return "completed", nil
	case sdk.TransactionStatusCanceled:
		return "expired", nil
	case sdk.TransactionStatusPastDue:
		return "failed", nil
	case sdk.TransactionStatusDraft, sdk.TransactionStatusReady, sdk.TransactionStatusBilled, sdk.TransactionStatusPaid:
		return "pending", nil
	default:
		return "", responseError("get transaction", false)
	}
}

// CreateCustomer creates a customer without adopting an existing identity by
// email. Reconcile an indeterminate result before issuing another request.
func (p *Provider) CreateCustomer(ctx context.Context, r bursar.CreateCustomerRequest) (string, error) {
	if p == nil || p.client == nil || !text(r.Email, r.IdempotencyKey) {
		return "", invalid("customer email and idempotency key are required")
	}
	req := &sdk.CreateCustomerRequest{Email: strings.TrimSpace(r.Email), CustomData: customData(r.Metadata)}
	if name := strings.TrimSpace(r.Name); name != "" {
		req.Name = &name
	}
	c, err := p.client.CreateCustomer(ctx, req)
	if err != nil {
		return "", requestError("create customer", err, true)
	}
	if c == nil || !validID(c.ID, "ctm_") {
		return "", responseError("create customer", true)
	}
	return c.ID, nil
}

// CreateCustomerPortalSession returns a temporary customer portal link.
// Paddle manages navigation from the portal.
func (p *Provider) CreateCustomerPortalSession(ctx context.Context, customerID, returnURL string) (string, error) {
	return p.portal(ctx, customerID, "", returnURL, false)
}

// CreateUpdatePaymentMethodSession returns the matching subscription's
// authenticated payment-method link from a fresh customer portal session.
func (p *Provider) CreateUpdatePaymentMethodSession(ctx context.Context, customerID, subscriptionID, returnURL string) (string, error) {
	if !validID(subscriptionID, "sub_") {
		return "", invalid("invalid subscription ID")
	}
	return p.portal(ctx, customerID, subscriptionID, returnURL, false)
}

// CreateSubscriptionPortalSession returns the exact subscription's management page.
func (p *Provider) CreateSubscriptionPortalSession(ctx context.Context, customerID, subscriptionID, returnURL string) (string, error) {
	if !validID(subscriptionID, "sub_") {
		return "", invalid("invalid subscription ID")
	}
	return p.portal(ctx, customerID, subscriptionID, returnURL, true)
}

func (p *Provider) portal(ctx context.Context, customerID, subscriptionID, returnURL string, viewSubscription bool) (string, error) {
	if p == nil || p.client == nil || !validID(customerID, "ctm_") || !text(returnURL) {
		return "", invalid("customer ID and return URL are required")
	}
	req := &sdk.CreateCustomerPortalSessionRequest{CustomerID: customerID}
	if subscriptionID != "" {
		req.SubscriptionIDs = []string{subscriptionID}
	}
	session, err := p.client.CreateCustomerPortalSession(ctx, req)
	if err != nil {
		return "", requestError("create portal session", err, false)
	}
	if session == nil || session.CustomerID != customerID {
		return "", responseError("create portal session", false)
	}
	if subscriptionID == "" && validURL(session.URLs.General.Overview) {
		return session.URLs.General.Overview, nil
	}
	for _, sub := range session.URLs.Subscriptions {
		if subscriptionID != "" && sub.ID == subscriptionID {
			if viewSubscription && validURL(sub.ViewSubscription) {
				return sub.ViewSubscription, nil
			}
			if !viewSubscription && validURL(sub.UpdateSubscriptionPaymentMethod) {
				return sub.UpdateSubscriptionPaymentMethod, nil
			}
		}
	}
	return "", responseError("create portal session", false)
}

// ListPaymentMethods returns only display-safe card data across all pages.
// Paddle does not expose a default card through this endpoint.
func (p *Provider) ListPaymentMethods(ctx context.Context, customerID string) ([]bursar.PaymentMethodInfo, error) {
	if p == nil || p.client == nil || !validID(customerID, "ctm_") {
		return nil, invalid("invalid customer ID")
	}
	items, err := p.client.ListCustomerPaymentMethods(ctx, &sdk.ListCustomerPaymentMethodsRequest{CustomerID: customerID})
	if err != nil {
		return nil, requestError("list payment methods", err, false)
	}
	type cardIdentity struct {
		brand, last4 string
		month, year  int
	}
	seen := make(map[cardIdentity]bool)
	var cards []bursar.PaymentMethodInfo
	for {
		item := items.Next(ctx)
		if item.Err() != nil {
			return nil, requestError("list payment methods", item.Err(), false)
		}
		if !item.Ok() {
			return cards, nil
		}
		method := item.Value()
		if method == nil || method.CustomerID != customerID {
			return nil, responseError("list payment methods", false)
		}
		if method.Type != sdk.SavedPaymentMethodTypeCard {
			continue
		}
		card := method.Card
		if card == nil || !validID(method.ID, "paymtd_") || card.Type == "" || len(card.Last4) != 4 || strings.Trim(card.Last4, "0123456789") != "" || card.ExpiryMonth < 1 || card.ExpiryMonth > 12 || card.ExpiryYear < 1000 {
			return nil, responseError("list payment methods", false)
		}
		key := cardIdentity{strings.ToLower(strings.TrimSpace(string(card.Type))), card.Last4, card.ExpiryMonth, card.ExpiryYear}
		if !seen[key] {
			cards = append(cards, bursar.PaymentMethodInfo{
				ID: method.ID, Last4: card.Last4, Brand: string(card.Type),
				ExpiryMonth: card.ExpiryMonth, ExpiryYear: card.ExpiryYear,
			})
			seen[key] = true
		}
	}
}

// GetInvoiceURL obtains a fresh PDF URL for a verified transaction. The
// deprecated Paddle invoice ID is not used for this API.
func (p *Provider) GetInvoiceURL(ctx context.Context, ref bursar.InvoiceReference) (string, error) {
	id := ref.ProviderPaymentID
	if id == "" {
		id = ref.ProviderInvoiceID
	}
	if p == nil || p.client == nil || !validID(id, "txn_") || (ref.ProviderInvoiceID != "" && ref.ProviderInvoiceID != id) {
		return "", invalid("a verified transaction ID is required")
	}
	pdf, err := p.client.GetTransactionInvoice(ctx, &sdk.GetTransactionInvoiceRequest{TransactionID: id})
	if err != nil {
		return "", requestError("get transaction invoice", err, false)
	}
	if pdf == nil || !validURL(pdf.URL) {
		return "", responseError("get transaction invoice", false)
	}
	return pdf.URL, nil
}

func customData(values map[string]string) sdk.CustomData {
	data := make(sdk.CustomData, len(values)+1)
	for k, v := range values {
		data[k] = v
	}
	return data
}

func validURL(value string) bool {
	u, err := url.Parse(value)
	return err == nil && u.Scheme == "https" && u.Hostname() != "" && u.User == nil
}

var idSuffix = regexp.MustCompile("^[a-z0-9]+$")

func validID(id, prefix string) bool {
	return strings.HasPrefix(id, prefix) && idSuffix.MatchString(id[len(prefix):])
}

func text(values ...string) bool {
	for _, v := range values {
		if strings.TrimSpace(v) == "" {
			return false
		}
	}
	return true
}

func invalid(message string) *bursar.BursarError {
	return bursar.NewError("Paddle "+message, bursar.ErrorOptions{Code: bursar.ErrorCodeConfig, Category: bursar.ErrorCategoryInvalidRequest})
}

func responseError(operation string, mutation bool) *bursar.BursarError {
	return bursar.NewError("Paddle returned invalid data for "+operation, bursar.ErrorOptions{Code: bursar.ErrorCodeProviderResponseInvalid, Category: bursar.ErrorCategoryUnavailable, Indeterminate: mutation})
}

func requestError(operation string, cause error, mutation bool) *bursar.BursarError {
	category := bursar.ErrorCategoryUnavailable
	if api, ok := errors.AsType[*paddleerr.Error](cause); ok && api.Status >= 400 && api.Status < 500 {
		switch api.Status {
		case http.StatusRequestTimeout, http.StatusConflict, http.StatusTooManyRequests:
			// Keep a pending mutation for reconciliation.
		case http.StatusNotFound:
			category = bursar.ErrorCategoryNotFound
		case http.StatusForbidden, http.StatusUnauthorized:
			category = bursar.ErrorCategoryForbidden
		case http.StatusPaymentRequired:
			category = bursar.ErrorCategoryPaymentRequired
		default:
			category = bursar.ErrorCategoryInvalidRequest
		}
	}
	unavailable := category == bursar.ErrorCategoryUnavailable
	return bursar.NewError("Paddle "+operation, bursar.ErrorOptions{
		Code: bursar.ErrorCodeProviderResponseInvalid, Category: category, Cause: cause,
		Retryable: !mutation && unavailable, Indeterminate: mutation && unavailable,
	})
}

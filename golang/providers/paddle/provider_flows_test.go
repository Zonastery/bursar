// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package paddle

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"reflect"
	"strings"
	"testing"

	sdk "github.com/PaddleHQ/paddle-go-sdk/v6"
	bursar "github.com/Zonastery/bursar/golang/v3"
)

// Exercise the unmodified SDK, including its HTTP encoding and response
// handling, at the network boundary.
type step struct {
	method, path, body, result string
}
type transport struct {
	t     *testing.T
	host  string
	steps []step
}

func (tr *transport) RoundTrip(r *http.Request) (*http.Response, error) {
	t := tr.t
	if len(tr.steps) == 0 {
		t.Fatalf("unexpected %s %s", r.Method, r.URL)
	}
	s := tr.steps[0]
	tr.steps = tr.steps[1:]
	if r.Method != s.method || r.URL.RequestURI() != s.path || r.URL.Host != tr.host || r.URL.Scheme != "https" {
		t.Fatalf("got %s %s, want %s %s on %s", r.Method, r.URL, s.method, s.path, tr.host)
	}
	if r.Header.Get("Authorization") != "Bearer api-key" || r.Header.Get("Idempotency-Key") != "" {
		t.Fatal("unexpected API headers")
	}
	if s.body != "" {
		var want, got any
		if json.Unmarshal([]byte(s.body), &want) != nil || r.Body == nil || json.NewDecoder(r.Body).Decode(&got) != nil || !reflect.DeepEqual(want, got) {
			t.Fatalf("body for %s = %#v, want %#v", s.path, got, want)
		}
	}
	if s.result == "timeout" {
		return nil, errors.New("timeout")
	}
	status, body := http.StatusOK, `{"data":`+s.result+`}`
	if s.result == "rejected" {
		status, body = http.StatusBadRequest, `{"error":{"type":"request_error","code":"bad_request","detail":"rejected"}}`
	}
	if s.result == "missing" {
		status, body = http.StatusNotFound, `{"error":{"type":"request_error","code":"not_found","detail":"missing"}}`
	}
	if strings.HasPrefix(s.result, `{"data":`) {
		body = s.result
	}
	return &http.Response{StatusCode: status, Body: io.NopCloser(strings.NewReader(body)), Header: http.Header{"Content-Type": {"application/json"}}, Request: r}, nil
}

const secret = "test-notification-secret"

func provider(t *testing.T, options Options, steps ...step) *Provider {
	t.Helper()
	host := "sandbox-api.paddle.com"
	if options.Environment == bursar.ProviderEnvironmentLive {
		host = "api.paddle.com"
	}
	tr := &transport{t: t, host: host, steps: steps}
	t.Cleanup(func() {
		if len(tr.steps) > 0 {
			t.Errorf("missing requests: %+v", tr.steps)
		}
	})
	options.APIKey, options.WebhookSecret = "api-key", secret
	options.HTTPClient = &http.Client{Transport: tr}
	p, err := New(options)
	if err != nil {
		t.Fatal(err)
	}
	return p
}

func checkout() bursar.CheckoutSessionRequest {
	return bursar.CheckoutSessionRequest{AccountID: "acct", ProductID: "pri_pack", Mode: "payment", Quantity: 2, SuccessURL: "https://app.test/success", CancelURL: "https://app.test/cancel", IdempotencyKey: "k", Metadata: map[string]string{"checkout_intent_id": "intent", "bursar_account_id": "spoof"}}
}

const (
	price        = `{"id":"pri_pack","billing_cycle":null,"status":"active"}`
	trial        = `{"id":"pri_pack","billing_cycle":{"interval":"month","frequency":1},"status":"active","trial_period":{"interval":"week","frequency":2}}`
	subscription = `{"id":"sub_1","status":"active","items":[{"price":{"id":"pri_old"},"quantity":1,"recurring":true}],"custom_data":{"unchanged":"yes"}}`
	canceling    = `{"id":"sub_1","status":"active","scheduled_change":{"action":"cancel"}}`
)

func TestCheckout(t *testing.T) {
	ctx := t.Context()
	for _, options := range []Options{{}, {Environment: "sandbox"}, {Environment: "live", CheckoutURL: "https://app.test/pay"}} {
		r := checkout()
		wantPrice, extra, count := price, "", 2
		if options.CheckoutURL != "" {
			r.Mode, r.Quantity, r.CustomerID = "subscription", 1, "ctm_1"
			r.Trial = &bursar.BillingInterval{Unit: "week", Count: 2}
			wantPrice, extra, count = trial, `,"customer_id":"ctm_1","checkout":{"url":"https://app.test/pay"}`, 1
		}
		p := provider(t, options,
			step{"GET", "/prices/pri_pack", "", wantPrice},
			step{"POST", "/transactions", fmt.Sprintf(`{"collection_mode":"automatic","items":[{"quantity":%d,"price_id":"pri_pack"}],"custom_data":{"checkout_intent_id":"intent","bursar_account_id":"acct"}%s}`, count, extra), `{"id":"txn_1","checkout":{"url":"https://app.test/pay?_ptxn=txn_1"}}`})
		session, err := p.CreateCheckoutSession(ctx, r)
		if err != nil || session.ID != "txn_1" || session.URL != "https://app.test/pay?_ptxn=txn_1" || session.CustomerID != r.CustomerID || r.Metadata["bursar_account_id"] != "spoof" {
			t.Fatalf("session %+v, %v", session, err)
		}
		if p.Name() != "paddle" || p.ProviderEnvironment() != options.Environment && !(options.Environment == "" && p.ProviderEnvironment() == "test") {
			t.Fatal("wrong provider scope")
		}
	}
	if p, err := New(Options{APIKey: "key", WebhookSecret: secret}); err != nil || p.ProviderEnvironment() != "test" {
		t.Fatalf("default environment: %v", err)
	}
}

func TestCheckoutErrors(t *testing.T) {
	for _, o := range []Options{{}, {APIKey: "key"}, {WebhookSecret: "secret"}, {APIKey: "key", WebhookSecret: "sec", Environment: "production"}, {APIKey: "key", WebhookSecret: "sec", CheckoutURL: "javascript:alert(1)"}} {
		if _, err := New(o); err == nil {
			t.Fatal("invalid options accepted")
		}
	}
	p := provider(t, Options{})
	for _, mutate := range []func(*bursar.CheckoutSessionRequest){
		func(r *bursar.CheckoutSessionRequest) { r.ProductID = "../" },
		func(r *bursar.CheckoutSessionRequest) { r.IdempotencyKey = " " },
		func(r *bursar.CheckoutSessionRequest) { r.Quantity = 0 },
		func(r *bursar.CheckoutSessionRequest) { r.Trial = &bursar.BillingInterval{Unit: "day", Count: 2} },
	} {
		r := checkout()
		mutate(&r)
		if _, err := p.CreateCheckoutSession(t.Context(), r); err == nil {
			t.Fatal("invalid input accepted")
		}
	}
	for _, tc := range []struct {
		price, result string
		unknown       bool
	}{
		{"timeout", "", false}, {`{"id":"pri_other"}`, "", false}, {trial, "", false},
		{price, "timeout", true}, {price, "rejected", false}, {price, `{"id":"txn_1","checkout":{"url":"javascript:alert(1)"}}`, true},
	} {
		steps := []step{{"GET", "/prices/pri_pack", "", tc.price}}
		if tc.result != "" {
			steps = append(steps, step{"POST", "/transactions", "", tc.result})
		}
		_, err := provider(t, Options{}, steps...).CreateCheckoutSession(t.Context(), checkout())
		e, ok := bursar.AsBursarError(err)
		if !ok || e.Indeterminate != tc.unknown || tc.unknown && e.Retryable {
			t.Fatalf("checkout result %q: %+v", tc.result, e)
		}
	}
}

func TestStatusAndManagement(t *testing.T) {
	ctx := t.Context()
	missing := provider(t, Options{}, step{"GET", "/transactions/txn_1", "", "missing"})
	if status, err := missing.GetCheckoutSessionStatus(ctx, "txn_1"); err != nil || status != "" {
		t.Fatalf("missing transaction %q, %v", status, err)
	}
	for status, want := range map[string]string{"completed": "completed", "canceled": "expired", "past_due": "failed", "paid": "pending", "ready": "pending", "unknown": ""} {
		p := provider(t, Options{}, step{"GET", "/transactions/txn_1", "", `{"id":"txn_1","status":"` + status + `"}`})
		got, err := p.GetCheckoutSessionStatus(ctx, "txn_1")
		if got != want || (err != nil) != (want == "") {
			t.Fatalf("%s: %q, %v", status, got, err)
		}
	}
	p := provider(t, Options{},
		step{"POST", "/customers", `{"email":"a@example.test","name":"B","custom_data":{"a":"b"}}`, `{"id":"ctm_1"}`},
		step{"POST", "/customers/ctm_1/portal-sessions", "", `{"customer_id":"ctm_1","urls":{"general":{"overview":"https://portal.test/home"}}}`},
		step{"POST", "/customers/ctm_1/portal-sessions", `{"subscription_ids":["sub_1"]}`, `{"customer_id":"ctm_1","urls":{"subscriptions":[{"id":"sub_2","update_subscription_payment_method":"https://portal.test/other"},{"id":"sub_1","update_subscription_payment_method":"https://portal.test/change"}]}}`},
		step{"POST", "/customers/ctm_1/portal-sessions", `{"subscription_ids":["sub_1"]}`, `{"customer_id":"ctm_1","urls":{"subscriptions":[{"id":"sub_2","view_subscription":"https://portal.test/other"},{"id":"sub_1","view_subscription":"https://portal.test/subscription"}]}}`},
		step{"GET", "/customers/ctm_1/payment-methods", "", `{"data":[{"id":"paymtd_1","customer_id":"ctm_1","type":"paypal"}],"meta":{"pagination":{"has_more":true,"next":"https://sandbox-api.paddle.com/customers/ctm_1/payment-methods?after=paymtd_1"}}}`},
		step{"GET", "/customers/ctm_1/payment-methods?after=paymtd_1", "", `{"data":[
			{"id":"paymtd_2","customer_id":"ctm_1","type":"card","card":{"last4":"0012","type":"visa","expiry_month":8,"expiry_year":2030}},
			{"id":"paymtd_3","customer_id":"ctm_1","type":"card","card":{"last4":"0012","type":"visa","expiry_month":8,"expiry_year":2030}}
		],"meta":{"pagination":{"has_more":false}}}`},
		step{"GET", "/transactions/txn_1/invoice", "", `{"url":"https://pdf.test/1"}`})
	if got, err := p.CreateCustomer(ctx, bursar.CreateCustomerRequest{Email: "a@example.test", Name: "B", Metadata: map[string]string{"a": "b"}, IdempotencyKey: "k"}); err != nil || got != "ctm_1" {
		t.Fatalf("customer %s, %v", got, err)
	}
	if got, err := p.CreateCustomerPortalSession(ctx, "ctm_1", "/"); err != nil || got != "https://portal.test/home" {
		t.Fatalf("portal %s, %v", got, err)
	}
	if got, err := p.CreateUpdatePaymentMethodSession(ctx, "ctm_1", "sub_1", "/"); err != nil || got != "https://portal.test/change" {
		t.Fatalf("update %s, %v", got, err)
	}
	if got, err := p.CreateSubscriptionPortalSession(ctx, "ctm_1", "sub_1", "/"); err != nil || got != "https://portal.test/subscription" {
		t.Fatalf("subscription portal %s, %v", got, err)
	}
	if got, err := p.ListPaymentMethods(ctx, "ctm_1"); err != nil || len(got) != 1 || got[0].Last4 != "0012" || got[0].IsDefault {
		t.Fatalf("cards %+v, %v", got, err)
	}
	if got, err := p.GetInvoiceURL(ctx, bursar.InvoiceReference{ProviderInvoiceID: "txn_1"}); err != nil || got != "https://pdf.test/1" {
		t.Fatalf("invoice %s, %v", got, err)
	}
}

func TestSubscriptionChanges(t *testing.T) {
	ctx := t.Context()
	const get = "/subscriptions/sub_1"
	const previewBody = `{"items":[{"price_id":"pri_new","quantity":1}],"proration_billing_mode":"prorated_immediately","on_payment_failure":"prevent_change"}`
	const updateBody = `{"items":[{"price_id":"pri_new","quantity":1}],"proration_billing_mode":"prorated_immediately","on_payment_failure":"prevent_change","custom_data":{"unchanged":"yes","plan":"pro"}}`
	const quote = `{"currency_code":"USD","next_billed_at":"2027-01-01T00:00:00Z",
		"recurring_transaction_details":{"totals":{"total":"2500","currency_code":"USD"}},
		"immediate_transaction":{"billing_period":{"starts_at":"2026-12-18T10:00:00Z"},
		"details":{"totals":{"total":"1000","grand_total":"800","credit":"200","grand_total_tax":"100","currency_code":"USD"},
		"line_items":[{"price_id":"pri_new","quantity":1,"unit_totals":{"subtotal":"900"},"totals":{"subtotal":"900","tax":"100"},"proration":{"rate":"0.5"},"product":{"name":"Pro"}}]}}}`
	p := provider(t, Options{},
		step{"GET", get, "", subscription}, step{"POST", get + "/cancel", `{"effective_from":"next_billing_period"}`, canceling},
		step{"GET", get, "", canceling}, step{"GET", get, "", canceling}, step{"PATCH", get, `{"scheduled_change":null}`, subscription},
		step{"GET", get, "", subscription}, step{"GET", get, "", subscription}, step{"PATCH", get + "/preview", previewBody, quote},
		step{"GET", get, "", subscription}, step{"PATCH", get, updateBody, `{"id":"sub_1","items":[{"price":{"id":"pri_new"},"quantity":1}]}`})
	for _, action := range []func() error{
		func() error { return p.CancelSubscription(ctx, "sub_1", "k") },
		func() error { return p.CancelSubscription(ctx, "sub_1", "k") },
		func() error { return p.ReactivateSubscription(ctx, "sub_1", "keep") },
		func() error { return p.ReactivateSubscription(ctx, "sub_1", "keep") },
	} {
		if err := action(); err != nil {
			t.Fatal(err)
		}
	}
	request := bursar.ProviderPlanChangeRequest{ProviderSubscriptionID: "sub_1", ProductID: "pri_new", Quantity: 1, Metadata: map[string]string{"plan": "pro"}}
	got, err := p.PreviewPlanChange(ctx, request)
	if err != nil || got.TotalAmount.String() != "1000" || got.SettlementAmount.String() != "800" || got.TaxAmount.String() != "100" || got.CustomerCredits.String() != "200" || len(got.LineItems) != 1 || got.LineItems[0].ProrationFactor.String() != "0.5" || got.RecurringAmount.String() != "2500" || got.NextBillingDate.Year() != 2027 {
		t.Fatalf("preview %+v, %v", got, err)
	}
	request.IdempotencyKey = "k"
	if _, err = p.ChangePlan(ctx, request); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []string{
		strings.Replace(quote, "0.5", "1.2", 1),
		strings.Replace(quote, "recurring_transaction_details", "missing", 1),
		strings.Replace(quote, "2500", "1.2", 1),
	} {
		var preview sdk.SubscriptionPreview
		if err := json.Unmarshal([]byte(bad), &preview); err != nil {
			t.Fatal(err)
		}
		if _, err := planPreview(&preview); err == nil {
			t.Fatal("invalid quote accepted")
		}
	}
}

func TestRejectUnsafeChanges(t *testing.T) {
	ctx := t.Context()
	p := provider(t, Options{}, step{"GET", "/subscriptions/sub_1", "", `{"id":"sub_1","items":[{},{}]}`})
	for _, r := range []bursar.ProviderPlanChangeRequest{
		{EffectiveAt: "next_billing_date"}, {Quantity: 0}, {ProductID: "pri_1", Quantity: 1, ProrationBillingMode: "difference_immediately"},
		{ProductID: "pri_1", Quantity: 1, PaymentFailure: "allow"}, {ProductID: "pri_1", Quantity: 1, ProviderSubscriptionID: "sub_1"},
	} {
		if _, err := p.PreviewPlanChange(ctx, r); err == nil {
			t.Fatal("unsafe change accepted")
		}
	}
	if _, err := p.ChangePlan(ctx, bursar.ProviderPlanChangeRequest{}); err == nil {
		t.Fatal("missing idempotency key accepted")
	}
	if _, err := planPreview(nil); err == nil {
		t.Fatal("missing preview accepted")
	}
	preview := &sdk.SubscriptionPreview{CurrencyCode: "EUR", RecurringTransactionDetails: sdk.TransactionDetailsPreview{Totals: sdk.TransactionTotals{CurrencyCode: "EUR", Total: "1200"}}}
	if q, err := planPreview(preview); err != nil || !q.TotalAmount.IsZero() || !q.TaxAmount.IsZero() {
		t.Fatalf("no immediate transaction: %+v, %v", q, err)
	}
	preview.ImmediateTransaction = &sdk.NextTransaction{Details: sdk.TransactionDetailsPreview{Totals: sdk.TransactionTotals{CurrencyCode: "EUR", Total: "1.20"}}}
	if _, err := planPreview(preview); err == nil {
		t.Fatal("malformed minor units accepted")
	}
}

func TestManagementFailureBoundaries(t *testing.T) {
	ctx := t.Context()
	// A provider must fail closed when customer data is incomplete, references
	// a different customer, or gives no usable management link.
	for _, resp := range []string{"timeout", `{"customer_id":"ctm_other","urls":{"general":{"overview":"https://wrong.test"}}}`, `{"customer_id":"ctm_1","urls":{"general":{"overview":"javascript:alert(1)"}}}`} {
		p := provider(t, Options{}, step{"POST", "/customers/ctm_1/portal-sessions", "", resp})
		if _, err := p.CreateCustomerPortalSession(ctx, "ctm_1", "/"); err == nil {
			t.Fatal("invalid session accepted")
		}
	}
	for _, resp := range []string{"timeout", `[{"customer_id":"ctm_other","type":"card"}]`, `[{"id":"paymtd_1","customer_id":"ctm_1","type":"card","card":{"last4":"123x","expiry_month":7,"expiry_year":2030,"type":"visa"}}]`} {
		p := provider(t, Options{}, step{"GET", "/customers/ctm_1/payment-methods", "", resp})
		if _, err := p.ListPaymentMethods(ctx, "ctm_1"); err == nil {
			t.Fatal("invalid payment method accepted")
		}
	}
	for _, resp := range []string{"timeout", `{}`} {
		p := provider(t, Options{}, step{"GET", "/transactions/txn_1/invoice", "", resp}, step{"GET", "/transactions/txn_1", "", resp}, step{"POST", "/customers", "", resp})
		if _, err := p.GetInvoiceURL(ctx, bursar.InvoiceReference{ProviderPaymentID: "txn_1"}); err == nil {
			t.Fatal("invalid invoice accepted")
		}
		if _, err := p.GetCheckoutSessionStatus(ctx, "txn_1"); err == nil {
			t.Fatal("invalid status accepted")
		}
		if _, err := p.CreateCustomer(ctx, bursar.CreateCustomerRequest{Email: "a@example.test", IdempotencyKey: "key"}); err == nil {
			t.Fatal("invalid customer accepted")
		}
	}
	p := provider(t, Options{})
	if _, err := p.GetInvoiceURL(ctx, bursar.InvoiceReference{ProviderPaymentID: "txn_1", ProviderInvoiceID: "txn_2"}); err == nil {
		t.Fatal("mismatched invoice accepted")
	}
	if _, err := p.GetCheckoutSessionStatus(ctx, "../"); err == nil {
		t.Fatal("invalid status ID accepted")
	}
	if _, err := p.CreateCustomer(ctx, bursar.CreateCustomerRequest{}); err == nil {
		t.Fatal("missing customer details accepted")
	}
	if _, err := p.CreateCustomerPortalSession(ctx, "ctm_1", ""); err == nil {
		t.Fatal("missing return URL accepted")
	}
	if _, err := p.CreateUpdatePaymentMethodSession(ctx, "ctm_1", "", "/"); err == nil {
		t.Fatal("missing subscription accepted")
	}
	if _, err := p.ListPaymentMethods(ctx, ""); err == nil {
		t.Fatal("missing customer ID accepted")
	}
}

func TestSubscriptionFailureBoundaries(t *testing.T) {
	ctx := t.Context()
	const path = "/subscriptions/sub_1"
	t.Run("unexpected seat count", func(t *testing.T) {
		p := provider(t, Options{}, step{"GET", path, "", subscription},
			step{"PATCH", path, "", `{"id":"sub_1","items":[{"price":{"id":"pri_new"},"quantity":2}]}`})
		_, err := p.ChangePlan(t.Context(), bursar.ProviderPlanChangeRequest{
			IdempotencyKey: "key", ProviderSubscriptionID: "sub_1", ProductID: "pri_new", Quantity: 1,
		})
		if e, ok := bursar.AsBursarError(err); !ok || !e.Indeterminate || e.Retryable {
			t.Fatalf("expected an indeterminate update, got %v", err)
		}
	})
	for _, failure := range []string{"rejected", "timeout"} {
		p := provider(t, Options{}, step{"GET", path, "", subscription}, step{"PATCH", path, "", failure})
		_, err := p.ChangePlan(ctx, bursar.ProviderPlanChangeRequest{IdempotencyKey: "key", ProviderSubscriptionID: "sub_1", ProductID: "pri_new", Quantity: 1})
		e, ok := bursar.AsBursarError(err)
		if !ok || e.Retryable || e.Indeterminate != (failure == "timeout") || (e.Category == bursar.ErrorCategoryInvalidRequest) != (failure == "rejected") {
			t.Fatalf("unsafe plan change error %q: %+v", failure, e)
		}
	}
	for _, resp := range []string{"timeout", `{"id":"sub_other"}`, `{"id":"sub_1","scheduled_change":{"action":"pause"}}`, `{"id":"sub_1","status":"paused"}`} {
		p := provider(t, Options{}, step{"GET", path, "", resp}, step{"GET", path, "", resp})
		if err := p.CancelSubscription(ctx, "sub_1", "key"); err == nil {
			t.Fatal("canceled unexpectedly")
		}
		if err := p.ReactivateSubscription(ctx, "sub_1", "key"); err == nil {
			t.Fatal("reactivated unexpectedly")
		}
	}
	for _, resp := range []string{"timeout", `{}`} {
		p := provider(t, Options{}, step{"GET", path, "", subscription}, step{"POST", path + "/cancel", "", resp}, step{"GET", path, "", canceling}, step{"PATCH", path, "", resp})
		if err := p.CancelSubscription(ctx, "sub_1", "key"); err == nil {
			t.Fatal("missing cancellation did not error")
		}
		if err := p.ReactivateSubscription(ctx, "sub_1", "key"); err == nil {
			t.Fatal("missing reactivation did not error")
		}
	}
	p := provider(t, Options{}, step{"GET", path, "", `{"id":"sub_1","status":"canceled"}`})
	if err := p.CancelSubscription(ctx, "sub_1", "key"); err != nil {
		t.Fatal(err)
	}
	if err := p.CancelSubscription(ctx, "sub_1", ""); err == nil {
		t.Fatal("missing cancellation operation key accepted")
	}
	if err := p.ReactivateSubscription(ctx, "sub_1", ""); err == nil {
		t.Fatal("missing reactivation operation key accepted")
	}
}

func TestSubscriptionPortalRejectsUnmatchedOrUnsafeLink(t *testing.T) {
	for _, response := range []string{
		`{"customer_id":"ctm_1","urls":{"subscriptions":[{"id":"sub_2","view_subscription":"https://portal.test/other"}]}}`,
		`{"customer_id":"ctm_1","urls":{"subscriptions":[{"id":"sub_1","view_subscription":"http://portal.test/insecure"}]}}`,
		`{"customer_id":"ctm_2","urls":{"subscriptions":[{"id":"sub_1","view_subscription":"https://portal.test/subscription"}]}}`,
	} {
		p := provider(t, Options{}, step{"POST", "/customers/ctm_1/portal-sessions", `{"subscription_ids":["sub_1"]}`, response})
		if _, err := p.CreateSubscriptionPortalSession(t.Context(), "ctm_1", "sub_1", "/"); err == nil {
			t.Fatalf("accepted invalid portal response: %s", response)
		}
	}
}

// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package paddle

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"strings"
	"testing"
	"time"

	bursar "github.com/Zonastery/bursar/golang/v3"
)

func signed(body []byte, at int64) bursar.WebhookRequest {
	mac := hmac.New(sha256.New, []byte(secret))
	fmt.Fprintf(mac, "%d:", at)
	mac.Write(body)
	return bursar.WebhookRequest{Header: http.Header{"Paddle-Signature": {fmt.Sprintf("ts=%d;h1=%x", at, mac.Sum(nil))}}, RawBody: body}
}

func delivery(eventType, data string) bursar.WebhookRequest {
	raw := fmt.Sprintf(`{"event_id":"evt_1","event_type":%q,"occurred_at":"2026-02-12T16:17:18.765432Z","data":%s}`, eventType, data)
	return signed([]byte(raw), time.Now().Unix())
}

func TestVerifiedTopupAndSignatureFailures(t *testing.T) {
	p := provider(t, Options{})
	raw, err := os.ReadFile("../../../tests/parity/paddle_webhooks.json")
	if err != nil {
		t.Fatal(err)
	}
	var shared map[string]json.RawMessage
	if err := json.Unmarshal(raw, &shared); err != nil {
		t.Fatal(err)
	}
	body := shared["topup"]
	now := time.Now().Unix()
	got, err := p.HandleWebhook(t.Context(), signed(body, now))
	if err != nil || !got.Received || got.Provider != ProviderName || got.EventID != "evt_01hv8x2acma2gz7he8kg2s0hna" || got.EventType != "transaction.completed" || got.Event == nil {
		t.Fatalf("notification %+v, %v", got, err)
	}
	e := got.Event
	if e.Type != bursar.BillingEventPaymentSucceeded || e.AccountID != "cc601e59-1379-428a-94eb-fa9aa097eb0f" || e.Customer.ProviderCustomerID != "ctm_01h04vsc0qhwtsbsxh3422wjs4" || e.Subscription != nil || !bytes.Equal(e.RawPayload, body) {
		t.Fatalf("event %+v", e)
	}
	payment := e.Payment
	if payment.Purpose != "credit_topup" || payment.AmountMinor != 1000 || payment.TaxMinor != 200 || payment.Currency != "USD" || payment.Refs.PriceID != "pri_01gsz8x8sawmvhz1pv30nge1ke" || payment.ProviderPaymentID != e.Metadata["paddle_transaction_id"] || payment.InvoiceID != "" {
		t.Fatalf("payment %+v", payment)
	}
	tampered := signed(body, now)
	tampered.RawBody = append(bytes.Clone(body), ' ')
	duplicate := signed(body, now)
	duplicate.Header.Add("Paddle-Signature", duplicate.Header.Get("Paddle-Signature"))
	lowercase := signed(body, now)
	lowercase.Header = http.Header{"paddle-signature": {lowercase.Header.Get("Paddle-Signature")}}
	if _, err := p.HandleWebhook(t.Context(), lowercase); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []bursar.WebhookRequest{{}, {RawBody: body}, tampered, duplicate, signed(body, now-60), signed(body, now+60), signed([]byte("{"), now), signed([]byte("{}"), now)} {
		if result, err := p.HandleWebhook(t.Context(), bad); err == nil || result.Received || result.Event != nil {
			t.Fatal("invalid webhook acknowledged")
		}
	}
}

func TestRotatedWebhookSecrets(t *testing.T) {
	p := provider(t, Options{})
	r := delivery("transaction.completed", transaction)
	ts, mac, _ := strings.Cut(r.Header.Get("Paddle-Signature"), ";")
	other := "h1=" + strings.Repeat("0", 64)
	for _, header := range []string{ts + ";" + other + ";" + mac, ts + ";" + mac + "; " + other} {
		r.Header.Set("Paddle-Signature", header)
		if got, err := p.HandleWebhook(t.Context(), r); err != nil || got.Event == nil {
			t.Fatalf("rotation %+v, %v", got, err)
		}
	}
	for _, header := range []string{mac, ts, ts + ";" + mac + ";" + ts, ts + ";" + mac + ";h1=invalid", ts + ";" + other + ";" + other} {
		r.Header.Set("Paddle-Signature", header)
		if _, err := p.HandleWebhook(t.Context(), r); err == nil {
			t.Fatal("invalid signature accepted")
		}
	}
}

const (
	metadata    = `"custom_data":{"bursar_account_id":"acct","checkout_intent_id":"intent","auto_recharge_attempt_id":"spoof","paddle_transaction_id":"spoof"}`
	period      = `{"starts_at":"2026-02-01T00:00:00Z","ends_at":"2026-03-01T00:00:00Z"}`
	transaction = `{"origin":"api","id":"txn_1","status":"completed","subscription_id":"sub_1","billing_period":` + period + `,"currency_code":"USD","items":[{"price":{"id":"pri_1","billing_cycle":{"interval":"month","frequency":1}}}],"details":{"totals":{"total":"100","tax":"10","currency_code":"USD"}},` + metadata + `}`
	lifecycle   = `{"id":"sub_1","transaction_id":"txn_1","status":"active","customer_id":"ctm_1","items":[{"price":{"id":"pri_1"}}],"billing_cycle":{"frequency":1,"interval":"month"},"current_billing_period":` + period + `,"scheduled_change":{"action":"cancel","effective_at":"2026-03-01T00:00:00Z"},"canceled_at":null,` + metadata + `}`
	adjustment  = `{"id":"adj_1","transaction_id":"txn_1","customer_id":"ctm_1","currency_code":"USD","totals":{"total":"1200"},"action":"refund","status":"approved","reason":"requested"}`
)

func TestTransactionOriginsAndLifecycle(t *testing.T) {
	p := provider(t, Options{})
	for _, tc := range []struct {
		origin  string
		regular bool
	}{
		{"api", true}, {"subscription_recurring", true}, {"subscription_charge", false}, {"subscription_update", false}, {"subscription_payment_method_change", false},
	} {
		raw := strings.Replace(transaction, "api", tc.origin, 1)
		got, err := p.HandleWebhook(t.Context(), delivery("transaction.completed", raw))
		if err != nil {
			t.Fatal(err)
		}
		e := got.Event
		if e.Payment.Purpose != "subscription" || e.Payment.AmountMinor != 90 || e.Payment.ProviderPaymentID != "txn_1" || *e.Subscription.CyclePayment != tc.regular || (e.Subscription.PeriodEnd != nil) != tc.regular || e.OccurredAt.Nanosecond() != 765432000 {
			t.Fatalf("%s: %+v", tc.origin, e)
		}
		if tc.origin == "api" {
			if e.Metadata["paddle_transaction_id"] != "txn_1" || e.Metadata["auto_recharge_attempt_id"] != nil {
				t.Fatalf("metadata %+v", e.Metadata)
			}
		} else if e.AccountID != "" || e.Metadata != nil {
			t.Fatalf("untrusted identity for %s", tc.origin)
		}
	}
	trial := strings.NewReplacer(`"100"`, `"0"`, `"10"`, `"0"`).Replace(transaction)
	if got, err := p.HandleWebhook(t.Context(), delivery("transaction.completed", trial)); err != nil || *got.Event.Subscription.CyclePayment {
		t.Fatalf("trial %+v, %v", got, err)
	}
	failed := strings.Replace(transaction, `"subscription_id":"sub_1"`, `"subscription_id":null`, 1)
	if got, err := p.HandleWebhook(t.Context(), delivery("transaction.payment_failed", failed)); err != nil || got.Event.Type != bursar.BillingEventPaymentFailed || got.Event.Payment.Purpose != "subscription" || got.Event.Subscription != nil || got.Event.Payment.InvoiceID != "" {
		t.Fatalf("failure %+v, %v", got, err)
	}
	if got, err := p.HandleWebhook(t.Context(), delivery("transaction.canceled", transaction)); err != nil || got.Event.Type != bursar.BillingEventCheckoutExpired {
		t.Fatalf("canceled %+v, %v", got, err)
	}
	for _, request := range []bursar.WebhookRequest{
		delivery("transaction.paid", transaction), delivery("transaction.completed", strings.Replace(transaction, "api", "web", 1)),
		delivery("transaction.canceled", strings.Replace(transaction, "api", "subscription_charge", 1)), delivery("adjustment.created", strings.Replace(adjustment, "refund", "credit", 1)),
	} {
		if got, err := p.HandleWebhook(t.Context(), request); err != nil || !got.Received || got.Event != nil {
			t.Fatalf("ignored %+v, %v", got, err)
		}
	}
}

func TestSubscriptions(t *testing.T) {
	p := provider(t, Options{})
	for _, tc := range []struct {
		kind, status string
		want         bursar.BillingEventType
	}{
		{"created", "active", bursar.BillingEventSubscriptionCreated}, {"activated", "active", bursar.BillingEventSubscriptionActivated},
		{"updated", "active", bursar.BillingEventSubscriptionUpdated}, {"trialing", "trialing", bursar.BillingEventSubscriptionUpdated},
		{"paused", "paused", bursar.BillingEventSubscriptionPaused}, {"resumed", "active", bursar.BillingEventSubscriptionResumed},
		{"past_due", "past_due", bursar.BillingEventSubscriptionUpdated}, {"canceled", "canceled", bursar.BillingEventSubscriptionCanceled},
	} {
		raw := strings.Replace(lifecycle, "active", tc.status, 1)
		if tc.kind == "canceled" {
			raw = strings.Replace(raw, "null", `"2026-03-01T00:00:00Z"`, 1)
		}
		got, err := p.HandleWebhook(t.Context(), delivery("subscription."+tc.kind, raw))
		if err != nil || got.Event.Type != tc.want {
			t.Fatalf("%s: %+v, %v", tc.kind, got, err)
		}
		e := got.Event
		sub := e.Subscription
		if sub.Status != tc.status || sub.Interval != "month" || sub.IntervalCount != 1 || sub.Refs.PriceID != "pri_1" || !*sub.CancelAtPeriodEnd || !sub.CancelAt.Equal(*sub.PeriodEnd) || (sub.EndedAt != nil) != (tc.kind == "canceled") || (sub.TrialEnd != nil) != (tc.kind == "trialing") {
			t.Fatalf("subscription %+v", sub)
		}
		if (tc.kind == "created") != (e.AccountID == "acct" && e.Metadata["paddle_transaction_id"] == "txn_1") {
			t.Fatal("unexpected identity")
		}
	}
}

func TestAdjustments(t *testing.T) {
	p := provider(t, Options{})
	for _, tc := range []struct {
		action, status, kind, want string
		eventType                  bursar.BillingEventType
	}{
		{"refund", "pending_approval", "created", "pending", bursar.BillingEventRefundCreated},
		{"refund", "approved", "updated", "succeeded", bursar.BillingEventRefundUpdated},
		{"refund", "rejected", "updated", "failed", bursar.BillingEventRefundFailed},
		{"chargeback_warning", "approved", "created", "needs_response", bursar.BillingEventDisputeCreated},
		{"chargeback", "approved", "created", "lost", bursar.BillingEventDisputeClosed},
		{"chargeback_reverse", "approved", "created", "won", bursar.BillingEventDisputeClosed},
		{"chargeback_warning", "reversed", "updated", "won", bursar.BillingEventDisputeClosed},
	} {
		raw := strings.NewReplacer("refund", tc.action, "approved", tc.status).Replace(adjustment)
		got, err := p.HandleWebhook(t.Context(), delivery("adjustment."+tc.kind, raw))
		if err != nil || got.Event.Type != tc.eventType {
			t.Fatalf("%s %+v, %v", tc.action, got, err)
		}
		if refund := got.Event.Refund; refund != nil {
			if refund.Status != tc.want || refund.AmountMinor != 1200 || refund.ProviderPaymentID != "txn_1" || refund.ProviderRefundID != "adj_1" {
				t.Fatalf("refund %+v", refund)
			}
		} else if dispute := got.Event.Dispute; dispute.Status != tc.want || dispute.ProviderDisputeID != "txn_1" || dispute.ProviderPaymentID != "txn_1" {
			t.Fatalf("dispute %+v", dispute)
		}
	}
}

func TestRejectMalformedSignedPayloads(t *testing.T) {
	p := provider(t, Options{})
	for _, tc := range []struct{ kind, raw, from, to string }{
		{"transaction.completed", transaction, `"100"`, `"1.2"`}, {"transaction.completed", transaction, `"100"`, `"9007199254740992"`},
		{"transaction.completed", transaction, `"10"`, `"200"`}, {"transaction.completed", transaction, `"sub_1"`, "null"},
		{"transaction.completed", transaction, "completed", "ready"}, {"transaction.completed", transaction, "pri_1", ""},
		{"transaction.completed", transaction, "checkout_intent_id", "fake"}, {"transaction.completed", transaction, `"tax":"10"`, `"tax":10`},
		{"subscription.created", lifecycle, "txn_1", ""}, {"subscription.created", lifecycle, "pri_1", ""}, {"subscription.updated", lifecycle, "month", "invalid"},
		{"subscription.updated", lifecycle, "2026-02", "2027-03"}, {"subscription.updated", lifecycle, `"effective_at":"2026`, `"effective_at":"bad`},
		{"subscription.updated", lifecycle, "null", `"not-a-date"`}, {"subscription.updated", lifecycle, `"frequency":1`, `"frequency":"one"`},
		{"adjustment.created", adjustment, "approved", "unrecognized"}, {"adjustment.created", adjustment, "1200", "0"},
		{"adjustment.created", adjustment, "txn_1", ""}, {"adjustment.created", adjustment, `"1200"`, "1200"},
	} {
		data := strings.Replace(tc.raw, tc.from, tc.to, 1)
		if _, err := p.HandleWebhook(t.Context(), delivery(tc.kind, data)); err == nil {
			t.Fatalf("accepted %s with %s replaced by %s", tc.kind, tc.from, tc.to)
		}
	}
}

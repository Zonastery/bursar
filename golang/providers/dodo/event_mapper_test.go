// Copyright 2026 Zonastery
// SPDX-License-Identifier: AGPL-3.0-only

package dodo

import (
	"encoding/json"
	"net/http"
	"strconv"
	"strings"
	"testing"
	"time"

	bursar "github.com/Zonastery/bursar/golang/v3"
	standardwebhooks "github.com/standard-webhooks/standard-webhooks/libraries/go"
)

const dodoTestWebhookKey = "whsec_c2VjcmV0Cg=="

func TestDodoPaymentCycleClassification(t *testing.T) {
	for _, tc := range []struct {
		name   string
		marker string
		want   *bool
	}{
		{"absent", "", nil}, {"new", `,"charge_type":"new"`, boolPointer(true)},
		{"renewal", `,"charge_type":"renewal"`, boolPointer(true)},
		{"plan change", `,"charge_type":"plan_change"`, boolPointer(false)},
		{"on demand", `,"charge_type":"on_demand"`, boolPointer(false)},
		{"unknown", `,"charge_type":"unknown"`, boolPointer(false)},
		{"null", `,"charge_type":null`, boolPointer(false)},
		{"payment method", `,"charge_type":"renewal","is_update_payment_method":true`, boolPointer(false)},
		{"empty periods", `,"charge_type":"renewal","service_periods":[]`, boolPointer(false)},
		{"matching period", `,"charge_type":"renewal","service_periods":[{"subscription_id":"sub"}]`, boolPointer(true)},
		{"different period", `,"charge_type":"renewal","service_periods":[{"subscription_id":"other"}]`, boolPointer(false)},
		{"null periods", `,"charge_type":"renewal","service_periods":null`, boolPointer(false)},
		{"marker only", `,"service_periods":[{}]`, boolPointer(false)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var data map[string]any
			payload := `{"payment_id":"pay","subscription_id":"sub","total_amount":1,"currency":"usd"` + tc.marker + `}`
			decoder := json.NewDecoder(strings.NewReader(payload))
			decoder.UseNumber()
			if err := decoder.Decode(&data); err != nil {
				t.Fatal(err)
			}
			event, err := mapDodoEvent("payment.succeeded", time.Now(), []byte(payload), data)
			if err != nil || event.Subscription == nil {
				t.Fatalf("event = %+v, %v", event, err)
			}
			got := event.Subscription.CyclePayment
			if (got == nil) != (tc.want == nil) || (got != nil && *got != *tc.want) {
				t.Fatalf("cycle = %v, want %v", got, tc.want)
			}
		})
	}
}

func TestDodoFailedPaymentDistinguishesPlanChangesAndRenewals(t *testing.T) {
	for _, tc := range []struct {
		chargeType string
		want       bool
	}{{"plan_change", false}, {"renewal", true}} {
		event, err := mapDodoEvent("payment.failed", time.Now(), nil, map[string]any{
			"payment_id": "pay_failed", "subscription_id": "sub", "total_amount": json.Number("1000"), "currency": "USD", "charge_type": tc.chargeType, "service_periods": []any{},
		})
		if err != nil || event.Subscription == nil || event.Subscription.CyclePayment == nil || *event.Subscription.CyclePayment != tc.want {
			t.Fatalf("charge type %s: event=%+v error=%v", tc.chargeType, event, err)
		}
	}
}

func TestDodoPaymentSubscriptionIdentity(t *testing.T) {
	for _, tc := range []struct {
		name, marker, expected string
		fails                  bool
	}{
		{"single listed", `,"subscription_ids":["sub"]`, "sub", false},
		{"multiple listed", `,"subscription_ids":["a","b"]`, "", true},
		{"conflicting", `,"subscription_id":"a","subscription_ids":["b"]`, "", true},
		{"unbound setup", `,"is_update_payment_method":true`, "", true},
		{"unbound renewal", `,"charge_type":"renewal"`, "", true},
		{"unbound on demand", `,"charge_type":"on_demand"`, "", true},
		{"unbound unknown", `,"charge_type":"unknown"`, "", true},
		{"multi flag", `,"is_multi_subscription":true`, "", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			payload := `{"payment_id":"pay","total_amount":1,"currency":"usd"` + tc.marker + `}`
			var data map[string]any
			decoder := json.NewDecoder(strings.NewReader(payload))
			decoder.UseNumber()
			if err := decoder.Decode(&data); err != nil {
				t.Fatal(err)
			}
			event, err := mapDodoEvent("payment.succeeded", time.Now(), []byte(payload), data)
			if tc.fails {
				if err == nil {
					t.Fatal("expected mapping error")
				}
				return
			}
			if err != nil || event.Subscription == nil || event.Subscription.ProviderSubscriptionID != tc.expected || event.Payment.Purpose != "subscription" {
				t.Fatalf("event = %+v, error = %v", event, err)
			}
		})
	}
}

func TestDodoOneTimePaymentWithoutSubscriptionMarkers(t *testing.T) {
	payload := `{"payment_id":"pay","total_amount":1,"currency":"usd","charge_type":null,"subscription_ids":[],"service_periods":[]}`
	var data map[string]any
	decoder := json.NewDecoder(strings.NewReader(payload))
	decoder.UseNumber()
	if err := decoder.Decode(&data); err != nil {
		t.Fatal(err)
	}
	event, err := mapDodoEvent("payment.succeeded", time.Now(), []byte(payload), data)
	if err != nil || event.Subscription != nil || event.Payment.Purpose != "credit_topup" {
		t.Fatalf("event = %+v, error = %v", event, err)
	}
}

func boolPointer(value bool) *bool { return &value }

func TestDodoWebhookMicrosecondIdentity(t *testing.T) {
	base := time.Date(2026, 9, 1, 0, 0, 0, 123000000, time.UTC)
	legacy := "dodo:subscription.updated:sub:2026-09-01T00:00:00.123Z"
	if got := dodoCanonicalEventID("subscription.updated", "sub", base); got != legacy {
		t.Fatalf("legacy ID = %q", got)
	}
	precise := base.Add(400*time.Microsecond + 789*time.Nanosecond)
	event, err := mapDodoEvent("subscription.updated", precise, nil, map[string]any{"subscription_id": "sub", "status": "active"})
	if err != nil || event.EventID != "dodo:subscription.updated:sub:2026-09-01T00:00:00.123401Z" || event.OccurredAt.Nanosecond() != 123401000 {
		t.Fatalf("event=%+v error=%v", event, err)
	}
	if event.DodoPreciseIdentity {
		t.Fatal("submicrosecond source timestamp must not be marked precise")
	}
	exact, err := mapDodoEvent("subscription.updated", base, []byte(`{"timestamp":"2026-09-01T00:00:00.123Z"}`), map[string]any{"subscription_id": "sub", "status": "active"})
	if err != nil || !exact.DodoPreciseIdentity {
		t.Fatalf("exact timestamp precision = %+v, %v", exact, err)
	}
	for _, tc := range []struct {
		timestamp string
		precise   bool
		exact     bool
	}{
		{"2026-09-01T00:00:00.123000000Z", true, false},
		{"2026-09-01T00:00:00.1230000001Z", false, true},
	} {
		raw := []byte(`{"timestamp":"` + tc.timestamp + `"}`)
		event, err := mapDodoEvent("subscription.updated", base, raw, map[string]any{"subscription_id": "sub", "status": "active"})
		if err != nil || event.DodoPreciseIdentity != tc.precise || event.DodoExactIdentity != tc.exact {
			t.Fatalf("source %s precision = %+v, %v", tc.timestamp, event, err)
		}
	}
	carry := dodoMicrosecondInstant(time.Date(2026, 9, 1, 0, 0, 0, 999999900, time.UTC))
	if !carry.Equal(time.Date(2026, 9, 1, 0, 0, 1, 0, time.UTC)) {
		t.Fatalf("carry = %v", carry)
	}
}

func TestSignedDodoWebhookRetainsExactSourceTimestamp(t *testing.T) {
	p, err := New(Options{APIKey: "test", WebhookKey: dodoTestWebhookKey, Environment: bursar.ProviderEnvironmentTest})
	if err != nil {
		t.Fatal(err)
	}
	tooLong := []byte(`{"business_id":"bus_test","type":"subscription.updated","timestamp":"2026-09-01T00:00:00.` + strings.Repeat("1", 240) + `Z","data":{"subscription_id":"sub","status":"active"}}`)
	if _, err := p.HandleWebhook(t.Context(), bursar.WebhookRequest{RawBody: tooLong, Header: signDodoWebhook(t, "wh_long", tooLong)}); err == nil {
		t.Fatal("oversized exact event ID was accepted")
	}
	for _, tc := range []struct {
		timestamp, wantID string
		nanos             int
		exact             bool
	}{
		{"2026-09-01T02:00:00.1234567001+02:00", "dodo:subscription.updated:sub:2026-09-01T00:00:00.1234567001Z", 123457000, true},
		{"2026-09-01T00:00:00.1234567002Z", "dodo:subscription.updated:sub:2026-09-01T00:00:00.1234567002Z", 123457000, true},
		{"2026-09-01T00:00:00.9999999999Z", "dodo:subscription.updated:sub:2026-09-01T00:00:00.9999999999Z", 0, true},
		{"2026-09-01T00:00:00.123000Z", "dodo:subscription.updated:sub:2026-09-01T00:00:00.123Z", 123000000, false},
	} {
		payload := []byte(`{"business_id":"bus_test","type":"subscription.updated","timestamp":"` + tc.timestamp + `","data":{"subscription_id":"sub","status":"active","previous_billing_date":"2026-09-01T00:00:00.123456789Z","next_billing_date":"2026-09-01T00:00:00.9999999999Z"}}`)
		result, err := p.HandleWebhook(t.Context(), bursar.WebhookRequest{RawBody: payload, Header: signDodoWebhook(t, "wh_exact", payload)})
		if err != nil || result.Event == nil || result.EventID != tc.wantID || result.Event.DodoExactIdentity != tc.exact || result.Event.DodoTrustedIdentity == tc.exact || result.Event.OccurredAt.Nanosecond() != tc.nanos {
			t.Fatalf("timestamp %s: result=%+v error=%v", tc.timestamp, result, err)
		}
		if result.Event.Subscription == nil || result.Event.Subscription.PeriodStart == nil || result.Event.Subscription.PeriodEnd == nil || result.Event.Subscription.PeriodStart.Format(time.RFC3339Nano) != "2026-09-01T00:00:00.123457Z" || result.Event.Subscription.PeriodEnd.Format(time.RFC3339Nano) != "2026-09-01T00:00:01Z" {
			t.Fatalf("periods were not rounded to database precision: %+v", result.Event.Subscription)
		}
	}
}

func TestHandleWebhookVerifiesAndMapsCanonicalPayment(t *testing.T) {
	p, err := New(Options{APIKey: "test", WebhookKey: dodoTestWebhookKey, Environment: bursar.ProviderEnvironmentTest})
	if err != nil {
		t.Fatal(err)
	}
	payload := []byte(`{"business_id":"bus_test","type":"payment.succeeded","timestamp":"2026-07-18T05:15:24Z","data":{"payment_id":"pay_123","subscription_id":"sub_123","customer_id":"cus_123","total_amount":2999,"tax":240,"currency":"usd","product_id":"prod_123","metadata":{"bursar_account_id":"acct_123","credits":"100"}}}`)
	request := bursar.WebhookRequest{RawBody: payload, Header: signDodoWebhook(t, "wh_123", payload)}

	result, err := p.HandleWebhook(t.Context(), request)
	if err != nil {
		t.Fatal(err)
	}
	if result.Event == nil {
		t.Fatal("expected normalized event")
	}
	event := result.Event
	if event.Type != bursar.BillingEventPaymentSucceeded || event.EventID != "dodo:payment.succeeded:pay_123:2026-07-18T05:15:24.000Z" {
		t.Fatalf("unexpected event: %#v", event)
	}
	if event.AccountID != "acct_123" || event.Payment.ProviderPaymentID != "pay_123" || event.Payment.AmountMinor != 2759 || event.Payment.TaxMinor != 240 || event.Payment.Currency != "USD" || event.Payment.Purpose != "subscription" {
		t.Fatalf("unexpected payment: %#v", event.Payment)
	}
	if event.Subscription == nil || event.Subscription.ProviderSubscriptionID != "sub_123" || event.Subscription.Status != "active" || event.Subscription.Refs == nil || event.Subscription.Refs.ProductID != "prod_123" {
		t.Fatalf("unexpected subscription: %#v", event.Subscription)
	}
	if event.Payment.Refs == nil || event.Payment.Refs.ProductID != "prod_123" {
		t.Fatalf("unexpected refs: %#v", event.Payment.Refs)
	}

	result2, err := p.HandleWebhook(t.Context(), request)
	if err != nil || result2.EventID != result.EventID {
		t.Fatalf("webhook retry was not deterministic: %#v, %v", result2, err)
	}
}

func TestHandleWebhookRejectsInvalidDodoSignature(t *testing.T) {
	p, err := New(Options{APIKey: "test", WebhookKey: dodoTestWebhookKey})
	if err != nil {
		t.Fatal(err)
	}
	payload := []byte(`{"business_id":"bus_test","type":"payment.failed","timestamp":"2026-07-18T05:15:24Z","data":{"payment_id":"pay_123","total_amount":10,"currency":"USD"}}`)
	headers := signDodoWebhook(t, "wh_bad", payload)
	payload[10] ^= 1
	if _, err := p.HandleWebhook(t.Context(), bursar.WebhookRequest{RawBody: payload, Header: headers}); err == nil {
		t.Fatal("expected invalid signature error")
	}
}

func TestHandleWebhookRejectsMalformedVerifiedPayloads(t *testing.T) {
	p, err := New(Options{APIKey: "test", WebhookKey: dodoTestWebhookKey})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := p.HandleWebhook(t.Context(), bursar.WebhookRequest{}); err == nil {
		t.Fatal("expected empty webhook body error")
	}
	for _, payload := range [][]byte{
		[]byte(`{"type":"payment.succeeded","timestamp":"2026-07-18T05:15:24Z"}`),
		[]byte(`{"type":"payment.succeeded","timestamp":"2026-07-18T05:15:24Z","data":"invalid"}`),
		[]byte(`{"type":"payment.failed","timestamp":"2026-07-18T05:15:24Z","data":{"payment_id":"pay_1"}}`),
	} {
		if _, err := p.HandleWebhook(t.Context(), bursar.WebhookRequest{RawBody: payload, Header: signDodoWebhook(t, "wh_malformed", payload)}); err == nil {
			t.Fatalf("expected malformed webhook error: %s", payload)
		}
	}
}

func TestHandleWebhookAcknowledgesUnsupportedDodoEventWithCanonicalID(t *testing.T) {
	p, err := New(Options{APIKey: "test", WebhookKey: dodoTestWebhookKey})
	if err != nil {
		t.Fatal(err)
	}
	payload := []byte(`{"business_id":"bus_test","type":"payment.processing","timestamp":"2026-07-18T05:15:24Z","data":{"payment_id":"pay_processing","status":"processing","total_amount":10,"currency":"USD"}}`)
	result, err := p.HandleWebhook(t.Context(), bursar.WebhookRequest{RawBody: payload, Header: signDodoWebhook(t, "wh_processing", payload)})
	if err != nil {
		t.Fatal(err)
	}
	if !result.Received || result.Event != nil || result.EventID != "dodo:payment.processing:pay_processing:2026-07-18T05:15:24.000Z" {
		t.Fatalf("unexpected unsupported-event result: %#v", result)
	}
}

func TestDodoMapperAllowlistAndTerminalStates(t *testing.T) {
	occurredAt := time.Date(2026, 7, 18, 5, 15, 24, 0, time.UTC)
	unknown, err := mapDodoEvent("payment.processing", occurredAt, nil, map[string]any{"payment_id": "pay_1"})
	if err != nil || unknown != nil {
		t.Fatalf("unsupported event should be acknowledged without normalization: %#v, %v", unknown, err)
	}

	cases := []struct {
		providerType string
		eventType    bursar.BillingEventType
		status       string
	}{
		{"subscription.on_hold", bursar.BillingEventSubscriptionUpdated, "past_due"},
		{"subscription.failed", bursar.BillingEventSubscriptionUpdated, "past_due"},
		{"subscription.cancelled", bursar.BillingEventSubscriptionCanceled, "canceled"},
		{"subscription.expired", bursar.BillingEventSubscriptionExpired, "expired"},
	}
	for _, tc := range cases {
		t.Run(tc.providerType, func(t *testing.T) {
			event, err := mapDodoEvent(tc.providerType, occurredAt, nil, map[string]any{
				"subscription_id":             "sub_1",
				"product_id":                  "prod_1",
				"cancel_at_next_billing_date": true,
				"next_billing_date":           "Sat Jul 18 2026 05:15:24 GMT+0000 (Coordinated Universal Time)",
			})
			if err != nil {
				t.Fatal(err)
			}
			if event.Type != tc.eventType || event.Subscription.Status != tc.status || event.Subscription.CancelAtPeriodEnd == nil || !*event.Subscription.CancelAtPeriodEnd || event.Subscription.PeriodEnd == nil {
				t.Fatalf("unexpected mapping: %#v", event)
			}
		})
	}
}

func TestDodoMapperValidatesFieldsAndVariants(t *testing.T) {
	occurredAt := time.Date(2026, 7, 18, 5, 15, 24, 0, time.UTC)
	paid, err := mapDodoEvent("payment.succeeded", occurredAt, nil, map[string]any{
		"payment_id": "pay_fx", "total_amount": json.Number("1200"), "tax": json.Number("200"), "currency": "EUR", "settlement_amount": json.Number("750"), "settlement_currency": "USD",
	})
	if err != nil || paid.Payment.AmountMinor != 1000 || paid.Payment.TaxMinor != 200 || paid.Payment.Currency != "EUR" {
		t.Fatalf("customer-currency payment = %+v, error = %v", paid, err)
	}
	if _, err := mapDodoEvent("payment.succeeded", occurredAt, nil, map[string]any{
		"payment_id": "pay_bad_tax", "total_amount": json.Number("100"), "tax": json.Number("101"), "currency": "EUR",
	}); err == nil {
		t.Fatal("tax exceeding total accepted")
	}
	if _, err := mapDodoEvent("payment.succeeded", occurredAt, nil, map[string]any{
		"payment_id": "pay_cart", "total_amount": json.Number("100"), "currency": "USD", "product_id": "first", "product_cart": []any{map[string]any{"product_id": "second"}},
	}); err == nil {
		t.Fatal("mixed product cart accepted")
	}
	cancelled, err := mapDodoEvent("payment.cancelled", occurredAt, nil, map[string]any{
		"payment_id": "pay_1", "total_amount": json.Number("2999"), "tax": json.Number("240"), "currency": "usd",
	})
	if err != nil {
		t.Fatal(err)
	}
	if cancelled.Type != bursar.BillingEventPaymentFailed || cancelled.Payment.Status != "canceled" || cancelled.Payment.AmountMinor != 2759 || cancelled.Payment.TaxMinor != 240 {
		t.Fatalf("unexpected canceled payment: %#v", cancelled.Payment)
	}
	if _, err := mapDodoEvent("refund.succeeded", occurredAt, nil, map[string]any{
		"refund_id": "ref_1", "payment_id": "pay_1", "refund_amount": json.Number("0"), "currency": "USD",
	}); err == nil {
		t.Fatal("expected positive refund amount validation")
	}
	if _, err := mapDodoEvent("payment.failed", occurredAt, nil, map[string]any{
		"payment_id": "pay_1", "total_amount": json.Number("1"), "currency": "USD", "metadata": map[string]any{"bursar_account_id": json.Number("3")},
	}); err == nil || !strings.Contains(err.Error(), "must be a string") {
		t.Fatalf("expected protected metadata validation, got %v", err)
	}
}

func TestDodoRefundAndDisputeVariants(t *testing.T) {
	occurredAt := time.Date(2026, 7, 18, 5, 15, 24, 0, time.UTC)
	for _, tc := range []struct {
		providerType string
		eventType    bursar.BillingEventType
		status       string
	}{
		{"refund.succeeded", bursar.BillingEventRefundCreated, "succeeded"},
		{"refund.failed", bursar.BillingEventRefundFailed, "failed"},
	} {
		t.Run(tc.providerType, func(t *testing.T) {
			event, err := mapDodoEvent(tc.providerType, occurredAt, nil, map[string]any{
				"refund_id": "ref_1", "payment_id": "pay_1", "refund_amount": json.Number("500"), "currency": "usd", "reason": "requested_by_customer",
			})
			if err != nil {
				t.Fatal(err)
			}
			if event.Type != tc.eventType || event.Refund.Status != tc.status || event.Refund.ProviderRefundID != "ref_1" || event.Refund.ProviderPaymentID != "pay_1" || event.Refund.Reason != "requested_by_customer" {
				t.Fatalf("unexpected refund: %#v", event.Refund)
			}
		})
	}

	for _, tc := range []struct {
		providerType string
		eventType    bursar.BillingEventType
		status       string
	}{
		{"dispute.opened", bursar.BillingEventDisputeCreated, "needs_response"},
		{"dispute.challenged", bursar.BillingEventDisputeCreated, "under_review"},
		{"dispute.won", bursar.BillingEventDisputeClosed, "won"},
		{"dispute.lost", bursar.BillingEventDisputeClosed, "lost"},
		{"dispute.accepted", bursar.BillingEventDisputeClosed, "lost"},
		{"dispute.cancelled", bursar.BillingEventDisputeClosed, "closed"},
		{"dispute.expired", bursar.BillingEventDisputeClosed, "closed"},
	} {
		t.Run(tc.providerType, func(t *testing.T) {
			event, err := mapDodoEvent(tc.providerType, occurredAt, nil, map[string]any{
				"dispute_id": "dp_1", "payment_id": "pay_1", "reason": "fraudulent",
			})
			if err != nil {
				t.Fatal(err)
			}
			if event.Type != tc.eventType || event.Dispute.Status != tc.status || event.Dispute.ProviderDisputeID != "dp_1" || event.Dispute.ProviderPaymentID != "pay_1" {
				t.Fatalf("unexpected dispute: %#v", event.Dispute)
			}
		})
	}
}

func signDodoWebhook(t *testing.T, id string, payload []byte) http.Header {
	t.Helper()
	webhook, err := standardwebhooks.NewWebhook(dodoTestWebhookKey)
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now().UTC()
	signature, err := webhook.Sign(id, now, payload)
	if err != nil {
		t.Fatal(err)
	}
	header := make(http.Header)
	header.Set("webhook-id", id)
	header.Set("webhook-signature", signature)
	header.Set("webhook-timestamp", strconv.FormatInt(now.Unix(), 10))
	return header
}

func TestSignedFailedPaymentPreservesCycleClassification(t *testing.T) {
	p, err := New(Options{APIKey: "test", WebhookKey: dodoTestWebhookKey, Environment: bursar.ProviderEnvironmentTest})
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, chargeType string
		update, want     bool
	}{
		{"renewal", "renewal", false, true},
		{"plan change", "plan_change", false, false},
		{"payment method update", "renewal", true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			payload, err := json.Marshal(map[string]any{"business_id": "bus_test", "type": "payment.failed", "timestamp": "2026-07-18T05:15:24Z", "data": map[string]any{"payment_id": "pay_123", "subscription_id": "sub_123", "total_amount": 2999, "currency": "USD", "charge_type": tc.chargeType, "is_update_payment_method": tc.update}})
			if err != nil {
				t.Fatal(err)
			}
			result, err := p.HandleWebhook(t.Context(), bursar.WebhookRequest{RawBody: payload, Header: signDodoWebhook(t, "wh_123", payload)})
			if err != nil {
				t.Fatal(err)
			}
			if result.Event == nil || result.Event.Subscription == nil || result.Event.Subscription.CyclePayment == nil || *result.Event.Subscription.CyclePayment != tc.want {
				t.Fatalf("unexpected cycle classification: %#v", result.Event)
			}
		})
	}
}

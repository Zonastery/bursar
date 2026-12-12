package bursar

import "testing"

func TestBillingClaimCyclePaymentPreservesPresence(t *testing.T) {
	for _, value := range []*bool{nil, boolPointerCycle(false), boolPointerCycle(true)} {
		event := BillingEvent{Subscription: &BillingSubscription{ProviderSubscriptionID: "sub", CyclePayment: value}}
		subscription := billingEventClaimEnvelope(event)["subscription"].(map[string]any)
		got, present := subscription["cyclePayment"]
		if present != (value != nil) || (value != nil && got != *value) {
			t.Fatalf("cyclePayment = %v (present %v), want %v", got, present, value)
		}
	}
}

func boolPointerCycle(value bool) *bool { return &value }

func TestDodoIdentityMarkerVersion(t *testing.T) {
	for _, tc := range []struct {
		event BillingEvent
		want  int
	}{
		{BillingEvent{Provider: "dodo", DodoPreciseIdentity: true}, 1},
		{BillingEvent{Provider: "dodo", DodoPreciseIdentity: true, DodoTrustedIdentity: true}, 3},
		{BillingEvent{Provider: "dodo", DodoExactIdentity: true}, 2},
	} {
		if got := billingEventClaimEnvelope(tc.event)["__bursarDodoIdentity"]; got != tc.want {
			t.Fatalf("marker = %v, want %v", got, tc.want)
		}
	}
}

func TestBillingClaimCancellationPresence(t *testing.T) {
	for _, tc := range []struct {
		name      string
		eventType BillingEventType
		sub       BillingSubscription
		present   bool
	}{
		{"invoice reference", BillingEventInvoiceCreated, BillingSubscription{}, false},
		{"explicit false", BillingEventInvoiceCreated, BillingSubscription{CancelAtPeriodEnd: new(false)}, true},
		{"true", BillingEventInvoiceCreated, BillingSubscription{CancelAtPeriodEnd: new(true)}, true},
		{"reactivation", BillingEventSubscriptionCancellationUnscheduled, BillingSubscription{}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			event := BillingEvent{Type: tc.eventType, Subscription: &tc.sub}
			subscription := billingEventClaimEnvelope(event)["subscription"].(map[string]any)
			if got, present := subscription["cancelAtPeriodEnd"]; present != tc.present || (present && got != (tc.sub.CancelAtPeriodEnd != nil && *tc.sub.CancelAtPeriodEnd)) {
				t.Fatalf("cancelAtPeriodEnd = %v, present=%v", got, present)
			}
		})
	}
}

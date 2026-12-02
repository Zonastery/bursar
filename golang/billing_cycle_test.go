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

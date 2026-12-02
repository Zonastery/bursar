package bursar

import (
	"context"
	"errors"
	"testing"
)

type accountProvisionStub struct {
	CreditStore
	calls    []AccountCreatedInput
	failures []error
}

func (s *accountProvisionStub) ProvisionSubjectAccount(_ context.Context, input AccountCreatedInput) (AccountCreatedResult, error) {
	s.calls = append(s.calls, input)
	if len(s.failures) > 0 {
		err := s.failures[0]
		s.failures = s.failures[1:]
		return AccountCreatedResult{}, err
	}
	return AccountCreatedResult{AccountID: input.AccountID, PlanKey: "starter", PlanAssigned: true, Grants: []GrantProgramAwardResult{{Amount: MustAmount("5")}}}, nil
}
func TestOnAccountCreatedRetriesAtomicProvision(t *testing.T) {
	store := &accountProvisionStub{failures: []error{NewStoreUnavailableError("temporary", errors.New("transport"))}}
	accounts, err := NewAccountService(store)
	if err != nil {
		t.Fatal(err)
	}
	input := AccountCreatedInput{AccountID: "account-1", EventKey: "signup-1", Region: "US", Metadata: CreditMetadata{"source": "signup"}}
	result, err := accounts.OnAccountCreated(context.Background(), input)
	if err != nil || result.PlanKey != "starter" || !result.PlanAssigned || len(result.Grants) != 1 {
		t.Fatalf("result=%+v err=%v", result, err)
	}
	if len(store.calls) != 2 || store.calls[0].EventKey != input.EventKey || store.calls[1].EventKey != input.EventKey || store.calls[1].Region != "US" {
		t.Fatalf("calls=%+v", store.calls)
	}
}
func TestOnAccountCreatedValidatesInput(t *testing.T) {
	var nilService *AccountService
	if _, err := nilService.OnAccountCreated(context.Background(), AccountCreatedInput{}); err == nil {
		t.Fatal("nil service accepted")
	}
	store := &accountProvisionStub{}
	service, _ := NewAccountService(store)
	for _, input := range []AccountCreatedInput{{EventKey: "event"}, {AccountID: "account"}} {
		if _, err := service.OnAccountCreated(context.Background(), input); err == nil {
			t.Fatal("invalid input accepted")
		}
	}
	if len(store.calls) != 0 {
		t.Fatal("invalid input reached store")
	}
	if _, err := NewAccountService(nil); err == nil {
		t.Fatal("missing dependencies accepted")
	}
}

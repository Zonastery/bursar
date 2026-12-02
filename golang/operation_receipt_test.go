package bursar

import (
	"context"
	"testing"
	"time"
)

type receiptStoreStub struct{ *creditsSurfaceStore }

func (s *receiptStoreStub) GetOperationReceipt(_ context.Context, userID, key string, kind OperationReceiptKind) (*OperationReceipt, error) {
	if userID != "user" || key != "key" || kind != OperationReceiptLease {
		return nil, nil
	}
	return &OperationReceipt{Kind: kind, ReceiptID: "lease", Status: "active"}, nil
}

func TestOperationReceiptCapability(t *testing.T) {
	service := &CreditsService{store: &receiptStoreStub{&creditsSurfaceStore{}}}
	receipt, err := service.GetOperationReceipt(context.Background(), "user", "key", OperationReceiptLease)
	if err != nil || receipt == nil || receipt.ReceiptID != "lease" {
		t.Fatalf("receipt = %+v, %v", receipt, err)
	}
	if _, err := service.GetOperationReceipt(context.Background(), "user", " ", OperationReceiptLease); err == nil {
		t.Fatal("accepted invalid key")
	}
	if _, err := service.GetOperationReceipt(context.Background(), "user", "key", "invalid"); err == nil {
		t.Fatal("accepted invalid kind")
	}
	service.store = &creditsSurfaceStore{}
	if _, err := service.GetOperationReceipt(context.Background(), "user", "key", OperationReceiptLease); err == nil {
		t.Fatal("accepted unsupported store")
	}
}

func TestOperationReceiptProjection(t *testing.T) {
	expires := time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC)
	row := map[string]any{"kind": "lease", "receipt_id": "lease", "operation": "completion", "requested": "3", "charged": nil, "allowance_amount": "1", "status": "active", "expires_at": expires, "ledger_entry_id": nil, "usage_charge_id": nil}
	receipt, err := operationReceiptFromRow(row, OperationReceiptLease)
	if err != nil || receipt.ReceiptID != "lease" || receipt.Charged != nil || !receipt.AllowanceAmount.Equal(MustAmount("1")) || receipt.ExpiresAt == nil || !receipt.ExpiresAt.Equal(expires) {
		t.Fatalf("receipt = %+v, %v", receipt, err)
	}
	if _, err := operationReceiptFromRow(row, OperationReceiptCharge); err == nil {
		t.Fatal("accepted mismatched kind")
	}
	row["requested"] = "invalid"
	if _, err := operationReceiptFromRow(row, OperationReceiptLease); err == nil {
		t.Fatal("accepted invalid amount")
	}
}

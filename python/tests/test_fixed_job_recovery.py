"""The native fixed-job workflow owns receipt validation and refund keys."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from bursar.credits.service import CreditsService
from bursar.errors import StoreError


def test_cancelled_missing_charge_needs_no_receipt_or_refund():
    store = MagicMock()
    store.cancel_missing_charge.return_value = "cancelled"
    credits = CreditsService(store=store)
    assert credits.recover_fixed_job("user", "operation", {"import"}) == "cancelled"
    store.get_operation_receipt.assert_not_called()
    store.reverse_usage_charge.assert_not_called()


def test_recorded_charge_is_validated_and_uses_shared_refund_key():
    store = MagicMock()
    store.cancel_missing_charge.return_value = "recorded"
    store.get_operation_receipt.return_value = SimpleNamespace(
        operation="import", status="recorded", usage_charge_id="id"
    )
    store.reverse_usage_charge.return_value = SimpleNamespace(
        error_code=None, reversal_id="reversal", refunded_amount=1, allowance_restored=0
    )
    credits = CreditsService(store=store)
    assert credits.recover_fixed_job("user", "operation", {"import"}) == "reversed"
    store.reverse_usage_charge.assert_called_once_with("user", "id", "fixed-job:id:refund", "orphaned_fixed_job", None)
    store.get_operation_receipt.return_value.operation = "other"
    with pytest.raises(StoreError, match="does not match"):
        credits.recover_fixed_job("user", "operation", {"import"})

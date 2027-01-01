from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from bursar import AutoRechargeEnableInput as PublicAutoRechargeEnableInput
from bursar.billing.auto_recharge_service import AutoRechargeProcessResult, AutoRechargeService
from bursar.billing.types import BillingAutoRechargeAttempt, BillingCustomerRecord
from bursar.commerce import AutoRechargeEnableInput
from bursar.commerce.service import CommerceAutoRecharge
from bursar.commerce.types import AutoRechargeInput
from bursar.errors import PaymentMethodRequiredError, ProviderCapabilityNotSupportedError
from bursar.providers.dodo.provider import DodoProvider
from bursar.providers.stripe.provider import StripeProvider
from bursar.providers.types import (
    PaymentMethodInfo,
    SavedPaymentChargeParams,
    SavedPaymentChargeRejectedError,
    SavedPaymentChargeResult,
)


@pytest.mark.asyncio
async def test_non_due_decision_never_calls_provider() -> None:
    billing = MagicMock()
    billing.auto_recharge_decision.return_value = "above_threshold"
    provider = MagicMock()
    result = await AutoRechargeService(billing).process_if_needed("user-1", provider)
    assert result.outcome == "above_threshold"
    billing.get_customer_by_user_id.assert_not_called()
    billing.claim_auto_recharge_attempt.assert_not_called()


@pytest.mark.asyncio
async def test_missing_payment_method_pauses_without_claim() -> None:
    billing = MagicMock()
    billing.auto_recharge_decision.return_value = "due"
    billing.get_auto_recharge_status.return_value.provider = "stripe"
    billing.get_customer_by_user_id.return_value = None
    provider = MagicMock()
    provider.provider = "stripe"
    provider.charge_saved_payment_method = AsyncMock()
    result = await AutoRechargeService(billing).process_if_needed("user-1", provider)
    assert result.outcome == "payment_method_required"
    billing.pause_auto_recharge.assert_called_once_with("user-1", "payment_method_required")
    billing.claim_auto_recharge_attempt.assert_not_called()


@pytest.mark.asyncio
async def test_charge_uses_claim_terms_and_attempt_id() -> None:
    billing = MagicMock()
    billing.auto_recharge_decision.return_value = "due"
    billing.get_auto_recharge_status.return_value.provider = "stripe"
    billing.get_customer_by_user_id.return_value = BillingCustomerRecord(provider="stripe", provider_customer_id="cus")
    billing.claim_auto_recharge_attempt.return_value = BillingAutoRechargeAttempt(
        id="attempt",
        user_id="user-1",
        provider="stripe",
        provider_product_id="price_db",
        quantity=2,
        quoted_amount_minor=1000,
        currency="USD",
        tax_behavior="unspecified",
    )
    provider = MagicMock()
    provider.provider = "stripe"
    provider.list_payment_methods = AsyncMock(
        return_value=[
            PaymentMethodInfo(
                id="card",
                last4="4242",
                brand="visa",
                expiry_month=12,
                expiry_year=2030,
                is_default=True,
            )
        ]
    )
    provider.charge_saved_payment_method = AsyncMock(
        return_value=SavedPaymentChargeResult(
            provider_payment_id="payment",
            status="processing",
            amount_minor=1000,
            currency="USD",
        )
    )
    result = await AutoRechargeService(billing).process_if_needed("user-1", provider)
    assert result.outcome == "submitted"
    args = provider.charge_saved_payment_method.await_args.args[0]
    assert (args.idempotency_key, args.product_id, args.quantity) == ("auto-recharge:attempt", "price_db", 2)
    assert (args.expected_amount_minor, args.expected_currency) == (1000, "USD")

    provider.charge_saved_payment_method.side_effect = SavedPaymentChargeRejectedError("mismatch")
    result = await AutoRechargeService(billing).process_if_needed("user-1", provider)
    assert result.outcome == "failed"
    update = billing.update_auto_recharge_attempt.call_args.args[0]
    assert (update.state, update.failure_code) == ("failed", "provider_terms_rejected")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "phase"),
    [
        ("stripe", "lookup"),
        ("stripe", "invalid"),
        ("stripe", "charge"),
        ("dodo", "lookup"),
        ("dodo", "invalid"),
        ("dodo", "charge"),
        ("dodo", "postcharge"),
    ],
)
async def test_real_provider_failure_classification(kind: str, phase: str) -> None:
    billing = MagicMock()
    billing.auto_recharge_decision.return_value = "due"
    billing.get_auto_recharge_status.return_value.provider = kind
    billing.get_customer_by_user_id.return_value = BillingCustomerRecord(provider=kind, provider_customer_id="cus")
    billing.claim_auto_recharge_attempt.return_value = BillingAutoRechargeAttempt(
        id="attempt",
        user_id="user",
        provider=kind,
        provider_product_id="product",
        quantity=1,
        quoted_amount_minor=500,
        currency="USD",
        tax_behavior="exclusive",
    )
    error = RuntimeError("network")
    create = AsyncMock(side_effect=error if phase == "charge" else None)
    if kind == "stripe":
        price = SimpleNamespace(
            unit_amount=500, currency=None if phase == "invalid" else "usd", tax_behavior="exclusive"
        )
        retrieve = AsyncMock(side_effect=error if phase == "lookup" else None, return_value=price)
        client = SimpleNamespace(
            v1=SimpleNamespace(
                prices=SimpleNamespace(retrieve_async=retrieve),
                payment_intents=SimpleNamespace(create_async=create),
            )
        )
        adapter = StripeProvider(event_sink=MagicMock(), webhook_secret="secret", get_client=lambda: cast(Any, client))
    else:
        price = SimpleNamespace(
            type="one_time_price",
            pay_what_you_want=False,
            price=500,
            currency="USD",
            discount_bps=0,
            discount=0,
            purchasing_power_parity=False,
            tax_inclusive=False,
        )
        product = SimpleNamespace(price=None if phase == "invalid" else price, pricing_mode=None)
        retrieve = AsyncMock(side_effect=error if phase == "lookup" else None, return_value=product)
        create.return_value = SimpleNamespace(payment_id="pay")
        client = SimpleNamespace(
            products=SimpleNamespace(retrieve=retrieve),
            checkout_sessions=SimpleNamespace(create=create),
            payments=SimpleNamespace(retrieve=AsyncMock(side_effect=error)),
        )
        adapter = DodoProvider(event_sink=MagicMock(), webhook_key="key", get_client=lambda: cast(Any, client))
    provider = MagicMock()
    provider.provider = kind
    provider.charge_saved_payment_method = adapter.charge_saved_payment_method
    provider.list_payment_methods = AsyncMock(
        return_value=[
            PaymentMethodInfo(id="pm", last4="4242", brand="visa", expiry_month=12, expiry_year=2030, is_default=True)
        ]
    )
    if phase == "lookup":
        with pytest.raises(SavedPaymentChargeRejectedError) as captured:
            await adapter.charge_saved_payment_method(
                SavedPaymentChargeParams(
                    customer_id="cus",
                    payment_method_id="pm",
                    product_id="product",
                    quantity=1,
                    expected_amount_minor=500,
                    expected_currency="USD",
                    expected_tax_behavior="exclusive",
                    metadata={},
                    idempotency_key="test",
                )
            )
        assert captured.value.__cause__ is error
    if phase in {"lookup", "invalid"}:
        result = await AutoRechargeService(billing).process_if_needed("user", provider)
        assert result.outcome == "failed"
        create.assert_not_awaited()
        assert billing.update_auto_recharge_attempt.call_args.args[0].state == "failed"
    else:
        with pytest.raises(RuntimeError, match="network"):
            await AutoRechargeService(billing).process_if_needed("user", provider)
        create.assert_awaited_once()
        assert billing.update_auto_recharge_attempt.call_args.args[0].state == "unknown"


@pytest.mark.asyncio
async def test_enable_checks_capability_and_payment_before_enrollment() -> None:
    billing = MagicMock()
    service = AutoRechargeService(billing)

    class Unsupported:
        provider = "unsupported"

    with pytest.raises(ProviderCapabilityNotSupportedError):
        await service.enable("user-1", Unsupported())  # type: ignore[arg-type]
    provider = MagicMock()
    provider.provider = "stripe"
    provider.charge_saved_payment_method = AsyncMock()
    billing.get_customer_by_user_id.return_value = None
    with pytest.raises(PaymentMethodRequiredError):
        await service.enable("user-1", provider, threshold=Decimal("20"))
    billing.enable_auto_recharge.assert_not_called()


@pytest.mark.asyncio
async def test_enrolled_provider_used_and_sweep_isolates_errors() -> None:
    commerce = MagicMock()
    commerce.billing.get_auto_recharge_status.return_value = MagicMock(enabled=True, provider="original")
    provider = MagicMock()
    commerce._providers.get = AsyncMock(return_value=provider)
    commerce.provider_for_account = AsyncMock()
    commerce.billing.auto_recharge.get_status = AsyncMock(return_value=None)
    commerce.billing.auto_recharge.enable = AsyncMock(return_value=None)
    commerce.billing.auto_recharge.retry = AsyncMock(return_value=AutoRechargeProcessResult(outcome="submitted"))
    commerce.billing.auto_recharge.process_if_needed = AsyncMock(
        return_value=AutoRechargeProcessResult(outcome="submitted")
    )
    commerce.billing.auto_recharge_decision.return_value = "due"
    recharge = CommerceAutoRecharge(commerce)
    await recharge.get_status("user-1")
    await recharge.enable(
        AutoRechargeEnableInput(account_id="user-1", topup_key="pack", quantity=2, threshold=Decimal("20"))
    )
    await recharge.retry(AutoRechargeInput(account_id="user-1"))
    await recharge.process_if_needed(AutoRechargeInput(account_id="user-1"))
    assert commerce._providers.get.await_count == 4
    commerce._providers.get.assert_awaited_with("original")
    commerce.provider_for_account.assert_not_awaited()
    commerce.billing.get_auto_recharge_status.assert_called_with("user-1", None)
    commerce.billing.auto_recharge.enable.assert_awaited_once_with(
        "user-1", provider, topup_key="pack", quantity=2, threshold=Decimal("20"), return_url=None
    )
    commerce.billing.list_due_auto_recharges.side_effect = [["a", "b"], ["c"], []]
    recharge.process_if_needed = AsyncMock(
        side_effect=[
            AutoRechargeProcessResult(outcome="submitted"),
            RuntimeError("network"),
            AutoRechargeProcessResult(outcome="above_threshold"),
        ]
    )
    result = await recharge.process_due(batch_size=2)
    assert result.processed == 3
    assert result.errors == 1
    assert result.outcomes == {"submitted": 1, "above_threshold": 1}
    assert commerce.billing.list_due_auto_recharges.call_args_list[1].args == ("b", 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [None, MagicMock(enabled=False, provider="old")])
async def test_unenrolled_recharge_uses_account_provider(status: object) -> None:
    commerce = MagicMock()
    commerce.billing.get_auto_recharge_status.return_value = status
    provider = MagicMock()
    commerce.provider_for_account = AsyncMock(return_value=provider)
    commerce._providers.get = AsyncMock()
    commerce.billing.auto_recharge.get_status = AsyncMock(return_value=None)

    await CommerceAutoRecharge(commerce).get_status("user-1")

    commerce.billing.get_auto_recharge_status.assert_called_once_with("user-1", None)
    commerce.provider_for_account.assert_awaited_once_with("user-1")
    commerce._providers.get.assert_not_awaited()
    commerce.billing.auto_recharge.get_status.assert_awaited_once_with("user-1", provider)


@pytest.mark.parametrize("field", ["topup_key", "quantity", "threshold"])
def test_recharge_terms_are_only_enable_inputs(field: str) -> None:
    assert PublicAutoRechargeEnableInput is AutoRechargeEnableInput
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        AutoRechargeInput.model_validate({"account_id": "user-1", field: "1"})
    assert issubclass(AutoRechargeEnableInput, AutoRechargeInput)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_size", [0, 1001])
async def test_recharge_sweep_rejects_invalid_batch_size(batch_size: int) -> None:
    with pytest.raises(ValueError, match="batch_size must be between 1 and 1000"):
        await CommerceAutoRecharge(MagicMock()).process_due(batch_size=batch_size)

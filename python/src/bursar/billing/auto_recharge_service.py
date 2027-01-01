"""Provider-neutral auto-recharge orchestration."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from bursar.billing.contracts import AutoRechargeAttemptUpdate
from bursar.billing.types import (
    AutoRechargeDecision,
    BillingAutoRechargeAttempt,
    BillingAutoRechargeStatus,
    BillingCustomerRecord,
)
from bursar.errors import (
    AutoRechargeDisabledError,
    AutoRechargeNotConfiguredError,
    AutoRechargeTermsOutOfRangeError,
    PaymentMethodRequiredError,
    ProviderCapabilityNotSupportedError,
    StoreError,
)
from bursar.providers.types import (
    PaymentMethodInfo,
    PaymentMethodsProvider,
    PaymentProvider,
    SavedPaymentChargeParams,
    SavedPaymentChargeProvider,
    SavedPaymentChargeRejectedError,
    SavedPaymentChargeResult,
)
from bursar.shared.diagnostics import persisted_diagnostic_summary

AutoRechargeOutcome = Literal[
    "disabled",
    "paused",
    "terms_changed",
    "already_processing",
    "above_threshold",
    "cooling_down",
    "limit_reached",
    "due",
    "payment_method_required",
    "submitted",
    "action_required",
    "failed",
]


class AutoRechargeProcessResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    outcome: AutoRechargeOutcome
    charge: SavedPaymentChargeResult | None = None


class AutoRechargeBillingPort(Protocol):
    def auto_recharge_decision(self, user_id: str) -> AutoRechargeDecision: ...
    def get_auto_recharge_status(self, user_id: str, provider: str | None) -> BillingAutoRechargeStatus | None: ...
    def enable_auto_recharge(
        self, user_id: str, provider: str, topup_key: str | None, quantity: int | None, threshold: Decimal | None
    ) -> str: ...
    def disable_auto_recharge(self, user_id: str) -> bool: ...
    def resume_auto_recharge(self, user_id: str) -> bool: ...
    def pause_auto_recharge(self, user_id: str, reason: str) -> bool: ...
    def claim_auto_recharge_attempt(self, user_id: str) -> BillingAutoRechargeAttempt | None: ...
    def update_auto_recharge_attempt(self, input: AutoRechargeAttemptUpdate) -> bool: ...
    def get_customer_by_user_id(self, user_id: str, provider: str | None = None) -> BillingCustomerRecord | None: ...


class AutoRechargeService:
    def __init__(self, billing: AutoRechargeBillingPort) -> None:
        self._billing = billing

    async def _payment_method(self, user_id: str, provider: PaymentProvider) -> tuple[str, PaymentMethodInfo] | None:
        customer = self._billing.get_customer_by_user_id(user_id, provider.provider)
        if customer is None:
            return None
        if not isinstance(provider, PaymentMethodsProvider):
            raise ProviderCapabilityNotSupportedError(provider.provider, "list_payment_methods")
        methods = await provider.list_payment_methods(customer.provider_customer_id)
        method = next((candidate for candidate in methods if candidate.is_default), None)
        if method is None and len(methods) == 1:
            method = methods[0]
        return (customer.provider_customer_id, method) if method is not None else None

    async def get_status(self, user_id: str, provider: PaymentProvider) -> BillingAutoRechargeStatus | None:
        return self._billing.get_auto_recharge_status(user_id, provider.provider)

    async def enable(
        self,
        user_id: str,
        provider: PaymentProvider,
        *,
        topup_key: str | None = None,
        quantity: int | None = None,
        threshold: Decimal | None = None,
        return_url: str | None = None,
    ) -> BillingAutoRechargeStatus | None:
        if not isinstance(provider, SavedPaymentChargeProvider):
            raise ProviderCapabilityNotSupportedError(provider.provider, "charge_saved_payment_method")
        if await self._payment_method(user_id, provider) is None:
            raise PaymentMethodRequiredError
        outcome = self._billing.enable_auto_recharge(user_id, provider.provider, topup_key, quantity, threshold)
        if outcome == "not_configured":
            raise AutoRechargeNotConfiguredError
        if outcome == "out_of_range":
            raise AutoRechargeTermsOutOfRangeError
        if outcome != "enabled":
            raise StoreError("auto-recharge enrollment returned an invalid outcome", indeterminate=True)
        await self.process_if_needed(user_id, provider, return_url=return_url)
        return await self.get_status(user_id, provider)

    def disable(self, user_id: str) -> None:
        self._billing.disable_auto_recharge(user_id)

    async def retry(
        self, user_id: str, provider: PaymentProvider, *, return_url: str | None = None
    ) -> AutoRechargeProcessResult:
        if self._billing.auto_recharge_decision(user_id) == "disabled":
            raise AutoRechargeDisabledError
        if not self._billing.resume_auto_recharge(user_id):
            return AutoRechargeProcessResult(outcome="terms_changed")
        return await self.process_if_needed(user_id, provider, return_url=return_url)

    async def process_if_needed(
        self,
        user_id: str,
        provider: PaymentProvider,
        *,
        return_url: str | None = None,
    ) -> AutoRechargeProcessResult:
        decision = self._billing.auto_recharge_decision(user_id)
        if decision != "due":
            return AutoRechargeProcessResult(outcome=decision)
        if not isinstance(provider, SavedPaymentChargeProvider):
            raise ProviderCapabilityNotSupportedError(provider.provider, "charge_saved_payment_method")
        status = self._billing.get_auto_recharge_status(user_id, provider.provider)
        if status is None or status.provider != provider.provider:
            return AutoRechargeProcessResult(outcome="terms_changed")
        payment = await self._payment_method(user_id, provider)
        if payment is None:
            self._billing.pause_auto_recharge(user_id, "payment_method_required")
            return AutoRechargeProcessResult(outcome="payment_method_required")
        customer_id, method = payment
        attempt = self._billing.claim_auto_recharge_attempt(user_id)
        if attempt is None:
            return AutoRechargeProcessResult(outcome=self._billing.auto_recharge_decision(user_id))
        if attempt.provider != provider.provider:
            self._billing.update_auto_recharge_attempt(
                AutoRechargeAttemptUpdate(
                    user_id=user_id, id=attempt.id, state="failed", failure_code="provider_changed"
                )
            )
            return AutoRechargeProcessResult(outcome="failed")
        try:
            charge = await provider.charge_saved_payment_method(
                SavedPaymentChargeParams(
                    customer_id=customer_id,
                    payment_method_id=method.id,
                    product_id=attempt.provider_product_id,
                    quantity=attempt.quantity,
                    expected_amount_minor=attempt.quoted_amount_minor,
                    expected_currency=attempt.currency,
                    expected_tax_behavior=attempt.tax_behavior,
                    return_url=return_url,
                    idempotency_key=f"auto-recharge:{attempt.id}",
                    metadata={
                        "auto_recharge_attempt_id": attempt.id,
                        "purpose": "credit_topup",
                        "bursar_account_id": user_id,
                    },
                )
            )
        except SavedPaymentChargeRejectedError:
            self._billing.update_auto_recharge_attempt(
                AutoRechargeAttemptUpdate(
                    user_id=user_id, id=attempt.id, state="failed", failure_code="provider_terms_rejected"
                )
            )
            return AutoRechargeProcessResult(outcome="failed")
        except Exception as error:
            self._billing.update_auto_recharge_attempt(
                AutoRechargeAttemptUpdate(
                    user_id=user_id,
                    id=attempt.id,
                    state="unknown",
                    failure_code="provider_request_failed",
                    failure_message=persisted_diagnostic_summary(error, "auto_recharge_provider_failed"),
                )
            )
            raise
        if charge.status == "requires_customer_action":
            self._billing.update_auto_recharge_attempt(
                AutoRechargeAttemptUpdate(
                    user_id=user_id,
                    id=attempt.id,
                    state="action_required",
                    provider_attempt_id=charge.provider_payment_id,
                )
            )
            return AutoRechargeProcessResult(outcome="action_required", charge=charge)
        if charge.status in {
            "succeeded",
            "processing",
            "requires_merchant_action",
            "requires_confirmation",
            "requires_capture",
            "partially_captured",
            "partially_captured_and_capturable",
        }:
            self._billing.update_auto_recharge_attempt(
                AutoRechargeAttemptUpdate(
                    user_id=user_id,
                    id=attempt.id,
                    state="processing",
                    provider_attempt_id=charge.provider_payment_id,
                )
            )
            return AutoRechargeProcessResult(outcome="submitted", charge=charge)
        self._billing.update_auto_recharge_attempt(
            AutoRechargeAttemptUpdate(
                user_id=user_id,
                id=attempt.id,
                state="failed",
                provider_attempt_id=charge.provider_payment_id,
                failure_code="payment_failed",
            )
        )
        return AutoRechargeProcessResult(outcome="failed", charge=charge)

from abc import ABC, abstractmethod
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from bursar.billing.contracts import (
    AutoRechargeAttemptClaim,
    AutoRechargeAttemptUpdate,
    AutoRechargeOperationalWindow,
    AutoRechargeProviderPaymentUpdate,
    BillingCreditGrantCreate,
    BillingDisputeUpsert,
    BillingInvoiceUpsert,
    BillingPaymentUpsert,
    BillingRefundUpsert,
    BillingSubscriptionChangeUpdate,
    BillingSubscriptionConflictCreate,
    CheckoutIntentCreate,
    CheckoutIntentUpdate,
)
from bursar.billing.types import (
    BillingAutoRechargeAttempt,
    BillingAutoRechargeProfile,
    BillingCreditPostingResult,
    BillingCustomerRecord,
    BillingEventClaim,
    BillingInvoiceCursor,
    BillingInvoicePage,
    BillingOfferResult,
    BillingPaymentRecord,
    BillingPreferences,
    BillingSubscriptionChange,
    BillingSubscriptionChangeInput,
    BillingSubscriptionState,
    BillingSubscriptionStatus,
    BillingTopupResult,
    CheckoutIntent,
    SubscriptionEntitlementOutcome,
)
from bursar.errors import CapabilityNotSupportedError

type BillingRefundAction = Literal["refund_recorded", "refund_clawback", "refund_grant_not_found"]


class BillingStore(ABC):
    def run_billing_event_transaction(self, callback: Callable[[], Any]) -> Any:
        """Run an event atomically when the backend supports transactions."""
        return callback()

    def observe_billing_invoice_outcome(self, _provider: str, _invoice_id: str, _outcome: str) -> bool:
        return True

    @abstractmethod
    def get_active_catalog_document(self) -> dict[str, Any] | None: ...

    @abstractmethod
    def get_active_catalog_revision(self) -> tuple[str, dict[str, Any]] | None:
        raise NotImplementedError

    @abstractmethod
    def create_or_get_checkout_intent(
        self,
        input: CheckoutIntentCreate,
    ) -> CheckoutIntent: ...

    def claim_checkout_dispatch(self, _intent_id: str, /) -> bool:
        """Atomically reserve the one provider call for a non-idempotent checkout."""
        raise CapabilityNotSupportedError("This store cannot claim a checkout dispatch")

    def checkout_session_matches(self, _intent_id: str, _account_id: str, _provider: str, _session_id: str, /) -> bool:
        """Verify the server-created checkout before trusting provider metadata."""
        raise CapabilityNotSupportedError("This store cannot verify a checkout session")

    @abstractmethod
    def update_checkout_intent(
        self,
        id: str,
        update: CheckoutIntentUpdate,
    ) -> None: ...

    @abstractmethod
    def grant_billing_credit(self, input: BillingCreditGrantCreate) -> BillingCreditPostingResult:
        raise NotImplementedError

    @abstractmethod
    def resolve_billing_offer(
        self,
        provider: str,
        product_id: str | None = None,
        price_id: str | None = None,
        account_id: str | None = None,
        intent_id: str | None = None,
        lookup_key: str | None = None,
    ) -> BillingOfferResult | None: ...

    @abstractmethod
    def claim_billing_event(
        self,
        provider: str,
        event_id: str,
        event_type: str,
        envelope: dict[str, Any] | None = None,
    ) -> BillingEventClaim: ...

    @abstractmethod
    def complete_billing_event(self, provider: str, event_id: str, claim_token: str) -> bool: ...

    @abstractmethod
    def fail_billing_event(self, provider: str, event_id: str, claim_token: str, error: str | None = None) -> bool: ...

    @abstractmethod
    def upsert_billing_customer(
        self,
        provider: str,
        provider_customer_id: str,
        user_id: str,
        email: str | None = None,
    ) -> None: ...

    @abstractmethod
    def upsert_billing_subscription(
        self,
        state: BillingSubscriptionState,
    ) -> None: ...

    @abstractmethod
    def get_billing_customer(
        self,
        provider: str,
        provider_customer_id: str,
    ) -> str | None: ...

    @abstractmethod
    def get_billing_subscription(
        self,
        provider: str,
        provider_subscription_id: str,
    ) -> BillingSubscriptionState | None: ...

    @abstractmethod
    def get_user_subscription(
        self,
        user_id: str,
        statuses: list[str] | None = None,
    ) -> BillingSubscriptionState | None: ...

    @abstractmethod
    def create_billing_subscription_change(
        self,
        input: BillingSubscriptionChangeInput,
    ) -> BillingSubscriptionChange: ...

    @abstractmethod
    def find_billing_subscription_change(
        self, provider: str, provider_subscription_id: str, operation_key: str
    ) -> BillingSubscriptionChange | None: ...

    @abstractmethod
    def get_open_billing_subscription_change(
        self,
        provider: str,
        provider_subscription_id: str,
    ) -> BillingSubscriptionChange | None: ...

    @abstractmethod
    def update_billing_subscription_change(
        self,
        id: str,
        update: BillingSubscriptionChangeUpdate,
    ) -> None: ...

    @abstractmethod
    def resolve_credit_topup(
        self,
        provider: str,
        product_id: str | None = None,
        price_id: str | None = None,
        checkout_intent_id: str | None = None,
        subject_id: str | None = None,
        provider_payment_id: str | None = None,
        recharge_attempt_id: str | None = None,
        billing_event_id: str | None = None,
        lookup_key: str | None = None,
    ) -> BillingTopupResult | None: ...

    @abstractmethod
    def resolve_billing_offer_by_lookup(
        self,
        provider: str,
        lookup_key: str,
    ) -> BillingOfferResult | None: ...

    @abstractmethod
    def resolve_credit_topup_by_lookup(
        self,
        provider: str,
        lookup_key: str,
    ) -> BillingTopupResult | None: ...

    @abstractmethod
    def upsert_billing_payment(
        self,
        input: BillingPaymentUpsert,
    ) -> str: ...

    @abstractmethod
    def upsert_billing_refund(
        self,
        input: BillingRefundUpsert,
    ) -> BillingRefundAction:
        raise NotImplementedError

    @abstractmethod
    def upsert_billing_invoice(
        self,
        input: BillingInvoiceUpsert,
    ) -> None: ...

    @abstractmethod
    def list_billing_invoices(
        self, user_id: str, *, limit: int = 100, cursor: BillingInvoiceCursor | None = None
    ) -> BillingInvoicePage: ...

    @abstractmethod
    def has_billing_invoice(self, user_id: str, provider: str, invoice_id: str) -> bool: ...

    @abstractmethod
    def upsert_billing_dispute(
        self,
        input: BillingDisputeUpsert,
    ) -> None: ...

    @abstractmethod
    def get_billing_payment(
        self,
        provider: str,
        provider_payment_id: str,
    ) -> BillingPaymentRecord | None: ...

    @abstractmethod
    def get_user_subscriptions(self, user_id: str) -> list[BillingSubscriptionState]: ...

    @abstractmethod
    def get_billing_preferences(self, user_id: str) -> BillingPreferences | None: ...

    @abstractmethod
    def upsert_billing_preferences(self, prefs: BillingPreferences) -> None: ...

    @abstractmethod
    def get_auto_recharge_profile(self, user_id: str) -> BillingAutoRechargeProfile | None: ...

    @abstractmethod
    def upsert_auto_recharge_profile(self, profile: BillingAutoRechargeProfile) -> None: ...

    @abstractmethod
    def claim_auto_recharge_attempt(
        self,
        input: AutoRechargeAttemptClaim,
    ) -> BillingAutoRechargeAttempt | None: ...

    @abstractmethod
    def update_auto_recharge_attempt(
        self,
        input: AutoRechargeAttemptUpdate,
    ) -> None: ...

    @abstractmethod
    def get_billing_customer_by_user_id(
        self,
        user_id: str,
        provider: str | None = None,
    ) -> BillingCustomerRecord | None: ...

    @abstractmethod
    def get_checkout_intent(self, id: str, subject_id: str) -> CheckoutIntent | None: ...

    @abstractmethod
    def find_checkout_intent(
        self, subject_id: str, operation_key: str, provider: str | None = None
    ) -> tuple[CheckoutIntent, dict] | None:
        raise NotImplementedError

    @abstractmethod
    def list_expired_grace_subscriptions(
        self,
        now: datetime,
        limit: int = 100,
    ) -> list[BillingSubscriptionState]: ...

    @abstractmethod
    def reconcile_subscription_entitlement(
        self,
        subject_id: str,
        subscription_id: str,
        billing_event_id: str,
        expected_status: BillingSubscriptionStatus,
        expected_provider_updated_at: str,
        plan_assigned_at: datetime | str | None,
        apply_entitlement: bool,
        reason: str,
    ) -> SubscriptionEntitlementOutcome: ...

    @abstractmethod
    def expire_subscription_grace_period(
        self,
        subject_id: str,
        subscription_id: str,
        expected_grace_ends_at: str,
        expired_at: str,
    ) -> bool: ...

    @abstractmethod
    def record_subscription_conflict(
        self,
        input: BillingSubscriptionConflictCreate,
    ) -> None: ...

    @abstractmethod
    def compute_topup_credits(self, amount_minor: int, topup_config: BillingTopupResult) -> Decimal: ...

    @abstractmethod
    def pseudonymize_financial_subject(self, user_id: str) -> bool: ...

    @abstractmethod
    def update_auto_recharge_attempt_by_provider_payment(
        self,
        input: AutoRechargeProviderPaymentUpdate,
    ) -> None: ...

    @abstractmethod
    def resume_auto_recharge_profile(self, profile: BillingAutoRechargeProfile) -> bool:
        raise NotImplementedError

    @abstractmethod
    def get_auto_recharge_operational_window(self, user_id: str) -> AutoRechargeOperationalWindow | None:
        raise NotImplementedError

    @abstractmethod
    def count_auto_recharge_attempts(
        self,
        user_id: str,
        since: str | datetime,
    ) -> int: ...

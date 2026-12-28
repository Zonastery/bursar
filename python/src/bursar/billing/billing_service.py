from __future__ import annotations

import inspect
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from bursar.billing.auto_recharge_service import AutoRechargeService
from bursar.billing.billing_store import BillingStore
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
from bursar.billing.service_types import (
    BillingProvisioningPort,
    BillingServiceOptions,
)
from bursar.billing.types import (
    BillingAutoRechargeAttempt,
    BillingAutoRechargeProfile,
    BillingCustomerRecord,
    BillingEvent,
    BillingEventResult,
    BillingEventType,
    BillingInvoiceCursor,
    BillingInvoicePage,
    BillingOfferResult,
    BillingPaymentRecord,
    BillingPreferences,
    BillingSubscriptionChange,
    BillingSubscriptionChangeInput,
    BillingSubscriptionInfo,
    BillingSubscriptionState,
    BillingSubscriptionStatus,
    BillingTopupResult,
    CheckoutIntent,
    SubscriptionEntitlementOutcome,
)
from bursar.errors import StoreError
from bursar.shared.callbacks import wait_for_callback
from bursar.shared.diagnostics import bounded_diagnostic_message, persisted_diagnostic_summary
from bursar.shared.logger import NormalizedLogger, normalize_logger


class _BillingEventRejectedError(StoreError):
    def __init__(self, result: BillingEventResult) -> None:
        super().__init__(result.error or "billing_event_not_handled")
        self.result = result


def _camelize_model_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key.split("_", 1)[0] + "".join(part.capitalize() for part in key.split("_")[1:])
            if "_" in key
            else key: _camelize_model_keys(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_camelize_model_keys(item) for item in value]
    return value


def _billing_event_claim_envelope(event: BillingEvent) -> dict[str, Any]:
    envelope = _camelize_model_keys(
        event.model_dump(
            mode="json",
            exclude={"occurred_at", "raw", "billing_event_id", "metadata"},
            exclude_none=True,
        )
    )
    if event.metadata is not None:
        envelope["metadata"] = event.metadata
    if event.provider == "dodo":
        if event.dodo_exact_identity:
            envelope["__bursarDodoIdentity"] = 2
        elif event.dodo_trusted_identity:
            envelope["__bursarDodoIdentity"] = 3
        elif event.dodo_precise_identity:
            envelope["__bursarDodoIdentity"] = 1
    return envelope


IGNORED_EVENT_TYPES: frozenset[BillingEventType] = frozenset(
    {
        BillingEventType.checkout_expired,
        BillingEventType.invoice_upcoming,
    }
)


@dataclass
class SubscriptionStateMerge:
    event_data: BillingSubscriptionInfo | None
    existing: BillingSubscriptionState | None

    def resolve(self, handler_override: Any, event_field: str, default: Any = None) -> Any:
        """Precedence: handler_override → event_data → existing → default."""
        if handler_override is not None:
            return handler_override
        if self.event_data is not None:
            event_val = getattr(self.event_data, event_field, None)
            if event_val is not None:
                return event_val
        if self.existing is not None:
            return getattr(self.existing, event_field, default)
        return default


class BillingService:
    auto_recharge: AutoRechargeService

    def __init__(
        self,
        billing_store: BillingStore,
        options: BillingServiceOptions | None = None,
        *,
        provisioning: BillingProvisioningPort | None = None,
    ) -> None:
        options = options or BillingServiceOptions()
        self._store = billing_store
        self._logger: NormalizedLogger = normalize_logger(options.logger)
        self._provisioning = provisioning
        self._event_handlers = options.event_handlers
        self._auto_select_entitlement_source = options.auto_select_entitlement_source
        self._past_due_grace_period_ms = options.past_due_grace_period_ms
        self.auto_recharge = AutoRechargeService(self)
        self._handlers = {
            BillingEventType.customer_created: self._handle_customer_upserted,
            BillingEventType.customer_updated: self._handle_customer_upserted,
            BillingEventType.customer_deleted: self._handle_customer_deleted,
            BillingEventType.checkout_completed: self._handle_checkout_completed,
            BillingEventType.subscription_created: self._handle_subscription_created,
            BillingEventType.subscription_updated: self._handle_subscription_updated,
            BillingEventType.subscription_activated: self._handle_subscription_activated,
            BillingEventType.subscription_renewed: self._handle_subscription_renewed,
            BillingEventType.subscription_plan_changed: self._handle_subscription_plan_changed,
            BillingEventType.subscription_cancellation_scheduled: self._handle_cancellation_scheduled,
            BillingEventType.subscription_cancellation_unscheduled: self._handle_cancellation_unscheduled,
            BillingEventType.subscription_canceled: self._handle_subscription_canceled,
            BillingEventType.subscription_expired: self._handle_subscription_expired,
            BillingEventType.subscription_paused: self._handle_subscription_paused,
            BillingEventType.subscription_resumed: self._handle_subscription_resumed,
            BillingEventType.subscription_trial_will_end: self._handle_trial_will_end,
            BillingEventType.invoice_paid: self._handle_invoice_paid,
            BillingEventType.invoice_created: self._handle_invoice_document,
            BillingEventType.invoice_finalized: self._handle_invoice_document,
            BillingEventType.invoice_finalization_failed: self._handle_invoice_document,
            BillingEventType.invoice_payment_action_required: self._handle_invoice_document,
            BillingEventType.invoice_voided: self._handle_invoice_document,
            BillingEventType.payment_succeeded: self._handle_payment_succeeded,
            BillingEventType.payment_failed: self._handle_payment_failed,
            BillingEventType.invoice_payment_failed: self._handle_payment_failed,
            BillingEventType.refund_created: self._handle_refund_created,
            BillingEventType.refund_updated: self._handle_refund_created,
            BillingEventType.refund_failed: self._handle_refund_created,
            BillingEventType.dispute_created: self._handle_dispute_created,
            BillingEventType.dispute_closed: self._handle_dispute_closed,
        }

    @property
    def has_provisioning(self) -> bool:
        return self._provisioning is not None

    def get_user_subscription(
        self,
        user_id: str,
    ) -> BillingSubscriptionState | None:
        return self._expire_grace_if_needed(
            self._store.get_user_subscription(
                user_id,
                statuses=["active", "trialing", "canceled", "past_due", "incomplete"],
            )
        )

    def get_active_subscription(
        self,
        user_id: str,
    ) -> BillingSubscriptionState | None:
        return self._store.get_user_subscription(
            user_id,
            statuses=["active", "trialing"],
        )

    def list_cancellable_provider_subscription_ids(self, user_id: str) -> list[str]:
        return [subscription.provider_subscription_id for subscription in self.list_cancellable_subscriptions(user_id)]

    def list_cancellable_subscriptions(self, user_id: str) -> list[BillingSubscriptionState]:
        cancellable_statuses = {
            BillingSubscriptionStatus.active,
            BillingSubscriptionStatus.trialing,
            BillingSubscriptionStatus.past_due,
            BillingSubscriptionStatus.incomplete,
            BillingSubscriptionStatus.unpaid,
            BillingSubscriptionStatus.paused,
        }
        return [
            subscription
            for subscription in self._store.get_user_subscriptions(user_id)
            if subscription.status in cancellable_statuses and subscription.provider_subscription_id
        ]

    def get_blocking_subscription(
        self,
        user_id: str,
    ) -> BillingSubscriptionState | None:
        return self._expire_grace_if_needed(
            self._store.get_user_subscription(
                user_id,
                statuses=["active", "trialing", "past_due", "incomplete"],
            )
        )

    def create_billing_subscription_change(
        self,
        input: BillingSubscriptionChangeInput,
    ) -> BillingSubscriptionChange:
        return self._store.create_billing_subscription_change(input)

    def find_billing_subscription_change(
        self, provider: str, provider_subscription_id: str, operation_key: str
    ) -> BillingSubscriptionChange | None:
        return self._store.find_billing_subscription_change(provider, provider_subscription_id, operation_key)

    def get_open_billing_subscription_change(
        self, provider: str, provider_subscription_id: str
    ) -> BillingSubscriptionChange | None:
        return self._store.get_open_billing_subscription_change(provider, provider_subscription_id)

    def update_billing_subscription_change(
        self,
        id: str,
        update: BillingSubscriptionChangeUpdate,
    ) -> None:
        self._store.update_billing_subscription_change(id, update)

    def _expire_grace_if_needed(self, subscription: BillingSubscriptionState | None) -> BillingSubscriptionState | None:
        if (
            not subscription
            or self._provisioning is None
            or subscription.status != BillingSubscriptionStatus.past_due
            or subscription.grace_expired_at
            or not subscription.grace_ends_at
            or not subscription.subscription_id
        ):
            return subscription
        try:
            expired = datetime.fromisoformat(subscription.grace_ends_at).timestamp() <= datetime.now(UTC).timestamp()
        except (TypeError, ValueError):
            expired = False
        if not expired:
            return subscription
        expired_at = datetime.now(UTC).isoformat()
        marked = self._store.expire_subscription_grace_period(
            subscription.user_id,
            subscription.subscription_id,
            subscription.grace_ends_at,
            expired_at,
        )
        return subscription.model_copy(update={"grace_expired_at": expired_at}) if marked else subscription

    def expire_past_due_grace_periods(
        self,
        now: datetime | None = None,
    ) -> int:
        """Atomically expire every still-current past-due grace period."""
        if self._provisioning is None:
            return 0
        effective_now = now or datetime.now(UTC)
        as_of = effective_now.isoformat()
        expired_count = 0
        for candidate in self._store.list_expired_grace_subscriptions(effective_now):
            if candidate.subscription_id is None or candidate.grace_ends_at is None:
                continue
            if self._store.expire_subscription_grace_period(
                candidate.user_id,
                candidate.subscription_id,
                candidate.grace_ends_at,
                as_of,
            ):
                expired_count += 1
        return expired_count

    def invalidate_offer_cache(self) -> None:
        """Invalidate offer resolution state.

        The Python store performs uncached lookups, so there is no local cache
        to clear. The method is retained to mirror the JavaScript capability.
        """

    def create_or_get_checkout_intent(
        self,
        input: CheckoutIntentCreate,
    ) -> CheckoutIntent:
        return self._store.create_or_get_checkout_intent(input)

    def claim_checkout_dispatch(self, intent_id: str) -> bool:
        return self._store.claim_checkout_dispatch(intent_id)

    def update_checkout_intent(
        self,
        id: str,
        update: CheckoutIntentUpdate,
    ) -> None:
        self._store.update_checkout_intent(id, update)

    def find_checkout_intent(
        self, subject_id: str, operation_key: str, provider: str | None = None
    ) -> tuple[CheckoutIntent, dict] | None:
        return self._store.find_checkout_intent(subject_id, operation_key, provider)

    def get_checkout_intent(self, id: str, subject_id: str) -> CheckoutIntent | None:
        return self._store.get_checkout_intent(id, subject_id)

    def get_user_preferences(self, user_id: str) -> BillingPreferences | None:
        """Get billing preferences for a user.

        Returns None if no preferences row exists.
        """
        return self._store.get_billing_preferences(user_id)

    def update_user_preferences(self, prefs: BillingPreferences) -> None:
        """Insert or update billing preferences for a user."""
        self._store.upsert_billing_preferences(prefs)

    def list_billing_invoices(
        self, user_id: str, *, limit: int = 100, cursor: BillingInvoiceCursor | None = None
    ) -> BillingInvoicePage:
        return self._store.list_billing_invoices(user_id, limit=limit, cursor=cursor)

    def has_billing_invoice(self, user_id: str, provider: str, invoice_id: str) -> bool:
        return self._store.has_billing_invoice(user_id, provider, invoice_id)

    def get_billing_payment(self, provider: str, provider_payment_id: str) -> BillingPaymentRecord | None:
        return self._store.get_billing_payment(provider, provider_payment_id)

    def upsert_billing_subscription(self, state: BillingSubscriptionState) -> None:
        self._store.upsert_billing_subscription(state)

    def get_customer_by_user_id(
        self,
        user_id: str,
        provider: str | None = None,
    ) -> BillingCustomerRecord | None:
        """Reverse lookup: find a user's billing customer record.

        Args:
            user_id: The user ID.
            provider: Optional provider filter. If None, returns the most recently updated.

        Returns:
            BillingCustomerRecord if found, None otherwise.
        """
        return self._store.get_billing_customer_by_user_id(user_id, provider)

    def resolve_offer(
        self,
        provider: str,
        product_id: str | None = None,
        price_id: str | None = None,
    ) -> BillingOfferResult | None:
        """Resolve a billing offer by provider and product/price IDs.

        This is a convenience wrapper around the store's resolveBillingOffer,
        so callers don't need to access the store directly.
        """
        return self._store.resolve_billing_offer(provider, product_id, price_id)

    def resolve_offer_by_lookup(
        self,
        provider: str,
        lookup_key: str,
    ) -> BillingOfferResult | None:
        return self._resolve_offer_by_lookup(provider, lookup_key)

    def resolve_topup(
        self,
        provider: str,
        product_id: str | None = None,
        price_id: str | None = None,
    ) -> BillingTopupResult | None:
        """Resolve a credit topup by provider and product/price IDs.

        This is a convenience wrapper around the store's resolveCreditTopup,
        so callers don't need to access the store directly.
        """
        return self._store.resolve_credit_topup(provider, product_id, price_id)

    def resolve_topup_by_lookup(
        self,
        provider: str,
        lookup_key: str,
    ) -> BillingTopupResult | None:
        return self._store.resolve_credit_topup_by_lookup(provider, lookup_key)

    def upsert_customer(
        self,
        provider: str,
        provider_customer_id: str,
        user_id: str,
        email: str | None = None,
    ) -> None:
        """Insert or update a billing customer record.

        This is a convenience wrapper around the store's upsert_billing_customer,
        so callers don't need to access the store directly.
        """
        self._store.upsert_billing_customer(provider, provider_customer_id, user_id, email)

    def get_auto_recharge_profile(self, user_id: str) -> BillingAutoRechargeProfile | None:
        return self._store.get_auto_recharge_profile(user_id)

    @property
    def provider_environment(self) -> str | None:
        return getattr(self._store, "provider_environment", None)

    def get_active_catalog_revision(self) -> tuple[str, dict[str, Any]] | None:
        return self._store.get_active_catalog_revision()

    def get_active_catalog_document(self) -> dict[str, Any] | None:
        """Return the source document for the active catalog revision."""
        return self._store.get_active_catalog_document()

    def upsert_auto_recharge_profile(self, profile: BillingAutoRechargeProfile) -> None:
        self._store.upsert_auto_recharge_profile(profile)

    def claim_auto_recharge_attempt(
        self,
        input: AutoRechargeAttemptClaim,
    ) -> BillingAutoRechargeAttempt | None:
        return self._store.claim_auto_recharge_attempt(input)

    def update_auto_recharge_attempt(
        self,
        input: AutoRechargeAttemptUpdate,
    ) -> None:
        self._store.update_auto_recharge_attempt(input)

    def update_auto_recharge_attempt_by_provider_payment(
        self,
        input: AutoRechargeProviderPaymentUpdate,
    ) -> None:
        self._store.update_auto_recharge_attempt_by_provider_payment(input)

    def resume_auto_recharge_profile(self, profile: BillingAutoRechargeProfile) -> bool:
        return self._store.resume_auto_recharge_profile(profile)

    def get_auto_recharge_operational_window(self, user_id: str) -> AutoRechargeOperationalWindow | None:
        return self._store.get_auto_recharge_operational_window(user_id)

    def count_auto_recharge_attempts(
        self,
        user_id: str,
        since: str | datetime,
    ) -> int:
        return self._store.count_auto_recharge_attempts(user_id, since)

    def pseudonymize_financial_subject(self, user_id: str) -> None:
        self._store.pseudonymize_financial_subject(user_id)

    def record_subscription_conflict(
        self,
        input: BillingSubscriptionConflictCreate,
    ) -> None:
        self._store.record_subscription_conflict(input)

    def _bind_paddle_event(self, event: BillingEvent) -> BillingEventResult | None:
        """Bind to durable server state before consuming a claim attempt."""
        pending = BillingEventResult(handled=False, error="subscription_lifecycle_pending")
        rejected = BillingEventResult(handled=False, error="invalid_request")
        adjustment = event.refund or event.dispute
        if adjustment:
            payment = self._store.get_billing_payment(event.provider, adjustment.provider_payment_id)
            if not payment or payment.status != "succeeded":
                return pending
            event.account_id = payment.user_id
            return None

        metadata = event.metadata or {}
        initial = event.event_type in {BillingEventType.subscription_created, BillingEventType.checkout_expired}
        if initial or "paddle_transaction_id" in metadata or not event.subscription:
            intent_id = metadata.get("checkout_intent_id")
            transaction_id = metadata.get("paddle_transaction_id")
            if not (
                event.account_id
                and isinstance(intent_id, str)
                and intent_id
                and isinstance(transaction_id, str)
                and transaction_id
            ):
                return rejected
            try:
                if str(UUID(intent_id)) != intent_id.lower() or str(UUID(event.account_id)) != event.account_id.lower():
                    return rejected
            except ValueError:
                return rejected
            if event.payment and event.payment.provider_payment_id != transaction_id:
                return rejected
            if not self._store.checkout_session_matches(intent_id, event.account_id, event.provider, transaction_id):
                return pending
        if event.subscription and event.event_type != BillingEventType.subscription_created:
            existing = self._store.get_billing_subscription(event.provider, event.subscription.provider_subscription_id)
            if not existing:
                return pending
            if event.account_id and event.account_id != existing.user_id:
                return rejected
            event.account_id = existing.user_id
        return None

    def ingest_billing_event(self, event: BillingEvent) -> BillingEventResult:
        if event.provider == "paddle":
            event = event.model_copy()
            rejection = self._bind_paddle_event(event)
            if rejection is not None:
                return rejection
        claim_envelope = _billing_event_claim_envelope(event)
        claim = self._store.claim_billing_event(
            event.provider,
            event.event_id,
            event.event_type,
            claim_envelope,
        )
        if claim.status == "duplicate":
            self._logger.debug(
                "duplicate billing event",
                {"provider": event.provider, "event_id": event.event_id},
            )
            return BillingEventResult(handled=True, action="duplicate")

        if claim.status == "busy":
            self._logger.debug(
                "billing event is already processing",
                {"provider": event.provider, "event_id": event.event_id},
            )
            return BillingEventResult(handled=False, error="claim_busy")

        if claim.status in {
            "invalid_request",
            "idempotency_conflict",
            "max_retries_exceeded",
        }:
            self._logger.warn(
                "permanent billing event claim rejection",
                {
                    "provider": event.provider,
                    "event_id": event.event_id,
                    "billing_event_id": claim.billing_event_id,
                    "status": claim.status,
                },
            )
            return BillingEventResult(handled=False, error=claim.status)

        if claim.status == "retry":
            self._logger.warn(
                "billing event retry — skipping",
                {"provider": event.provider, "event_id": event.event_id},
            )
            return BillingEventResult(handled=False, error="claim_failed_retry")
        if not claim.claim_token:
            return BillingEventResult(handled=False, error="claim_token_missing")

        if isinstance(self._store, BillingStore) and event.event_type in {
            BillingEventType.payment_succeeded,
            BillingEventType.payment_failed,
            BillingEventType.invoice_payment_failed,
            BillingEventType.invoice_paid,
            BillingEventType.refund_created,
            BillingEventType.refund_updated,
            BillingEventType.refund_failed,
        }:
            event.billing_event_id = claim.billing_event_id
            return self._process_claimed_financial_event(event, claim.claim_token)

        try:
            event.billing_event_id = claim.billing_event_id
            result = self._route_event(event, fire_callbacks=False)
        except Exception as exc:
            return self._record_billing_event_failure(event, claim.claim_token, exc)

        if not result.handled:
            message = bounded_diagnostic_message(
                result.error,
                "billing_event_not_handled",
            )
            self._record_billing_event_failure(
                event,
                claim.claim_token,
                message,
                log_as_error=False,
                trusted_code=True,
            )
            return result.model_copy(update={"error": message})

        try:
            completed = self._store.complete_billing_event(
                event.provider,
                event.event_id,
                claim.claim_token,
            )
        except Exception as exc:
            return self._record_billing_event_failure(event, claim.claim_token, exc)

        if not completed:
            return self._record_billing_event_failure(
                event,
                claim.claim_token,
                "billing_event_completion_rejected",
                trusted_code=True,
            )
        if result.action not in {"ignored", "stale_subscription_event", "stale_payment_event"}:
            self._fire_event_handlers(event, event.account_id)
        return result

    def _process_claimed_financial_event(self, event: BillingEvent, claim_token: str) -> BillingEventResult:
        def process_payment() -> BillingEventResult:
            outcome = (
                "paid"
                if event.event_type == BillingEventType.invoice_paid
                else "failed"
                if event.event_type in {BillingEventType.payment_failed, BillingEventType.invoice_payment_failed}
                else None
            )
            accepted = True
            if outcome and event.invoice and event.subscription and event.subscription.cycle_payment is not False:
                accepted = self._store.observe_billing_invoice_outcome(
                    event.provider, event.invoice.provider_invoice_id, outcome
                )
            result = (
                self._route_event(event, fire_callbacks=False)
                if accepted
                else self._record_stale_invoice_payment(event)
            )
            if not result.handled:
                raise _BillingEventRejectedError(result)
            if not self._store.complete_billing_event(event.provider, event.event_id, claim_token):
                raise _BillingEventRejectedError(
                    BillingEventResult(handled=False, error="billing_event_completion_rejected")
                )
            return result

        try:
            result = self._store.run_billing_event_transaction(process_payment)
        except _BillingEventRejectedError as exc:
            self._record_billing_event_failure(
                event, claim_token, exc.result.error, log_as_error=False, trusted_code=True
            )
            return exc.result
        except Exception as exc:
            return self._record_billing_event_failure(event, claim_token, exc)
        if result.action not in {"stale_payment_event", "stale_subscription_event"}:
            self._fire_event_handlers(event, event.account_id)
        return result

    def _record_stale_invoice_payment(self, event: BillingEvent) -> BillingEventResult:
        payment = event.payment
        if payment and event.invoice and payment.provider_payment_id != event.invoice.provider_invoice_id:
            uid = self._resolve_account_id(event)
            if not uid:
                return BillingEventResult(handled=False, error="account_not_found")
            if not self._store.get_billing_payment(event.provider, payment.provider_payment_id):
                self._store.upsert_billing_payment(
                    BillingPaymentUpsert(
                        provider=event.provider,
                        provider_payment_id=payment.provider_payment_id,
                        provider_invoice_id=event.invoice.provider_invoice_id,
                        user_id=uid,
                        amount_minor=payment.amount_minor,
                        tax_minor=payment.tax_minor,
                        currency=payment.currency,
                        purpose=payment.purpose,
                        status="failed",
                        provider_updated_at=event.occurred_at,
                    )
                )
        return BillingEventResult(handled=True, action="stale_payment_event")

    def _record_billing_event_failure(
        self,
        event: BillingEvent,
        claim_token: str,
        error: object | None,
        *,
        log_as_error: bool = True,
        trusted_code: bool = False,
    ) -> BillingEventResult:
        message = (
            bounded_diagnostic_message(error, "billing_event_processing_failed")
            if trusted_code
            else persisted_diagnostic_summary(error, "billing_event_processing_failed")
        )
        log = self._logger.error if log_as_error else self._logger.warn
        log(
            "failed to handle billing event",
            {
                "provider": event.provider,
                "event_id": event.event_id,
                "error": message,
            },
        )
        failed = self._store.fail_billing_event(
            event.provider,
            event.event_id,
            claim_token,
            message,
        )
        if not failed:
            self._logger.warn(
                "billing event failure was not persisted",
                {
                    "provider": event.provider,
                    "event_id": event.event_id,
                },
            )
        return BillingEventResult(handled=False, error=message)

    def _route_event(self, event: BillingEvent, *, fire_callbacks: bool = True) -> BillingEventResult:
        handler = self._handlers.get(event.event_type)
        if handler is None:
            if event.event_type in IGNORED_EVENT_TYPES:
                if event.event_type == BillingEventType.checkout_expired:
                    self._update_checkout_intent_from_event(event, "expired")
                return BillingEventResult(handled=True, action="ignored")
            event_type_name = (
                event.event_type.value if isinstance(event.event_type, BillingEventType) else str(event.event_type)
            )
            self._logger.warn(
                "unhandled billing event type (marking as failed)",
                {"event_type": event_type_name},
            )
            return BillingEventResult(handled=False, error="unhandled_event_type")
        result = handler(event)
        if (
            fire_callbacks
            and result.handled
            and result.action not in {"stale_subscription_event", "stale_payment_event"}
        ):
            self._fire_event_handlers(event, event.account_id)
        return result

    def _update_checkout_intent_from_event(
        self,
        event: BillingEvent,
        status: Literal["completed", "failed", "expired"],
    ) -> None:
        intent_id = event.metadata.get("checkout_intent_id") if event.metadata else None
        if isinstance(intent_id, str) and intent_id:
            account_id = self._resolve_account_id(event)
            if not account_id:
                raise StoreError("checkout_intent_account_unresolved")
            self._store.update_checkout_intent(
                intent_id,
                CheckoutIntentUpdate(status=status, expected_provider=event.provider, expected_account_id=account_id),
            )

    def _fire_event_handlers(self, event: BillingEvent, account_id: str | None) -> None:
        if not account_id:
            return
        handler = self._event_handlers.get(event.event_type)
        if handler is None:
            return
        try:
            result = handler(event, account_id)
            if inspect.isawaitable(result):
                wait_for_callback(result)
        except Exception as exc:
            self._logger.error(
                "event handler failed",
                {
                    "provider": event.provider,
                    "event_id": event.event_id,
                    "error": persisted_diagnostic_summary(exc, "billing_event_callback_failed"),
                },
            )

    def _resolve_account_id(self, event: BillingEvent) -> str | None:
        if event.account_id:
            return event.account_id
        if event.customer and event.customer.provider_customer_id:
            uid = self._store.get_billing_customer(
                event.provider,
                event.customer.provider_customer_id,
            )
            if uid:
                event.account_id = uid
                return uid
        if event.subscription and event.subscription.provider_subscription_id:
            existing = self._store.get_billing_subscription(
                event.provider,
                event.subscription.provider_subscription_id,
            )
            if existing and existing.user_id:
                event.account_id = existing.user_id
                return existing.user_id
        # Refund/dispute events (e.g. a Stripe dashboard refund) carry no customer
        # or subscription — the only link to the user is the stored payment row.
        # Without this tier a refund's credit clawback is silently skipped (parity
        # with the JS resolveAccountId payment fallback).
        provider_payment_id = (
            (event.payment.provider_payment_id if event.payment else None)
            or (event.refund.provider_payment_id if event.refund else None)
            or (event.dispute.provider_payment_id if event.dispute else None)
        )
        if provider_payment_id:
            payment = self._store.get_billing_payment(event.provider, provider_payment_id)
            if payment is not None and payment.user_id:
                uid = payment.user_id
                event.account_id = uid
                return uid
        return None

    def _offer_for_event(
        self, event: BillingEvent, initial: bool = False, account_id: str | None = None
    ) -> tuple[BillingOfferResult | None, str | None, str | None, str | None]:
        if not event.subscription:
            return None, None, None, None
        refs = event.subscription.refs
        has_intent = initial and event.metadata is not None and "checkout_intent_id" in event.metadata
        intent_id = event.metadata.get("checkout_intent_id") if has_intent and event.metadata else None
        if has_intent and (not isinstance(intent_id, str) or not intent_id.strip()):
            raise StoreError("invalid checkout intent")
        if not refs:
            if has_intent:
                raise StoreError("checkout offer reference is missing")
            return None, None, None, None
        if intent_id:
            offer = self._store.resolve_billing_offer(
                event.provider,
                product_id=refs.product_id,
                price_id=refs.price_id,
                account_id=account_id or self._resolve_account_id(event),
                intent_id=intent_id,
                lookup_key=refs.lookup_key,
            )
        else:
            offer = self._store.resolve_billing_offer(
                event.provider,
                product_id=refs.product_id,
                price_id=refs.price_id,
            )
        if not offer and refs.lookup_key:
            offer = self._resolve_offer_by_lookup(event.provider, refs.lookup_key)
        if not offer:
            return None, None, None, None
        return offer, offer.offer_key, offer.plan, offer.offer_id

    def _resolve_offer_by_lookup(self, provider: str, lookup_key: str) -> BillingOfferResult | None:
        result = self._store.resolve_billing_offer_by_lookup(provider, lookup_key)
        if result and result.offer_key and result.plan:
            return result
        return None

    def _subscription_state(
        self,
        event: BillingEvent,
        uid: str,
        existing: BillingSubscriptionState | None = None,
        *,
        status: str | None = None,
        cancel_at_period_end: bool | None = None,
        offer_key: str | None = None,
        plan_key: str | None = None,
        offer_id: str | None = None,
        interval: str | None = None,
        interval_count: int | None = None,
        metadata: dict[str, Any] | None = None,
        grace_ends_at: str | None = None,
        grace_expired_at: str | None = None,
    ) -> BillingSubscriptionState:
        if not event.subscription:
            raise TypeError("billing subscription event requires subscription data")
        sub = event.subscription
        merger = SubscriptionStateMerge(sub, existing)

        _status = status
        if _status is None and sub.status is not None:
            _status = sub.status.value
        if _status is None and existing is not None:
            _status = existing.status.value if existing.status else None
        if _status is None:
            _status = "incomplete"

        return BillingSubscriptionState(
            billing_event_id=event.billing_event_id,
            user_id=uid,
            provider=event.provider,
            provider_subscription_id=sub.provider_subscription_id,
            provider_customer_id=(event.customer.provider_customer_id if event.customer else None)
            or (existing.provider_customer_id if existing else None),
            offer_key=merger.resolve(offer_key, "offer_key"),
            offer_id=offer_id if offer_id is not None else (existing.offer_id if existing else None),
            plan=merger.resolve(plan_key, "plan"),
            status=BillingSubscriptionStatus(_status),
            current_period_start=sub.period_start or (existing.current_period_start if existing else None),
            current_period_end=sub.period_end or (existing.current_period_end if existing else None),
            trial_end=sub.trial_end or (existing.trial_end if existing else None),
            cancel_at=sub.cancel_at or (existing.cancel_at if existing else None),
            ended_at=(
                sub.ended_at or (existing.ended_at if existing else None)
                if _status in {"incomplete_expired", "canceled", "expired"}
                else None
            ),
            grace_ends_at=(
                grace_ends_at or (existing.grace_ends_at if existing else None)
                if _status == BillingSubscriptionStatus.past_due.value
                else None
            ),
            grace_expired_at=(
                grace_expired_at or (existing.grace_expired_at if existing else None)
                if _status == BillingSubscriptionStatus.past_due.value
                else None
            ),
            provider_updated_at=event.occurred_at,
            cancel_at_period_end=merger.resolve(cancel_at_period_end, "cancel_at_period_end", False),
            interval=merger.resolve(interval, "interval"),
            interval_count=merger.resolve(interval_count, "interval_count"),
            metadata=(
                metadata
                if metadata is not None
                else (
                    {
                        **(existing.metadata or {} if existing else {}),
                        **(event.metadata or {}),
                    }
                    if event.metadata or (existing and existing.metadata)
                    else None
                )
            ),
        )

    def _apply_subscription_event(
        self,
        event: BillingEvent,
        *,
        status: str | None = None,
        cancel_at_period_end: bool | None = None,
        resolve_offers: bool = True,
        action: str = "",
    ) -> BillingEventResult:
        """Common path for all subscription event handlers."""
        uid = self._resolve_account_id(event)
        if not uid:
            return BillingEventResult(handled=False, error="account_not_found")
        if not event.subscription:
            return BillingEventResult(handled=False, error="no_subscription_data")

        existing = self._store.get_billing_subscription(
            event.provider,
            event.subscription.provider_subscription_id,
        )

        offer = None
        offer_key = None
        plan_key = None
        offer_id = None
        if resolve_offers:
            offer, offer_key, plan_key, offer_id = self._offer_for_event(event, existing is None, uid)

        # Paddle sends subscription.updated for item changes as well as
        # status-only changes. Only a new price can settle a plan change.
        if (
            event.provider == "paddle"
            and action == "subscription_updated"
            and existing
            and offer_id
            and offer_id != existing.offer_id
        ):
            action = "plan_changed"
        preserved_allowance_anchor = None
        if action == "plan_changed" and self._provisioning is not None:
            preserved_allowance_anchor = self._provisioning.get_user_plan(uid).plan_assigned_at

        pending = None
        if action == "plan_changed":
            pending = self._store.get_open_billing_subscription_change(
                event.provider,
                event.subscription.provider_subscription_id,
            )

        state_metadata = None
        if action == "plan_changed":
            state_metadata = {
                **(existing.metadata or {} if existing else {}),
                **(event.metadata or {}),
                "pendingPlanChange": None,
            }
        subscription_state = self._subscription_state(
            event,
            uid,
            existing,
            status=status,
            cancel_at_period_end=cancel_at_period_end,
            offer_key=offer_key if offer_key is not None else (existing.offer_key if existing else None),
            plan_key=plan_key if plan_key is not None else (existing.plan if existing else None),
            offer_id=offer_id if offer_id is not None else (existing.offer_id if existing else None),
            interval=offer.interval if offer else None,
            interval_count=offer.interval_count if offer else None,
            metadata=state_metadata,
        )
        self._store.upsert_billing_subscription(subscription_state)

        outcome = self._reconcile_subscription_event(
            uid,
            event,
            subscription_state,
            preserve_allowance_anchor=action == "plan_changed",
            preserved_allowance_anchor=preserved_allowance_anchor,
        )
        if outcome == "stale":
            return BillingEventResult(handled=True, action="stale_subscription_event")
        if pending is not None and (event.provider != "paddle" or pending.to_offer_id == offer_id):
            self._store.update_billing_subscription_change(
                pending.id,
                BillingSubscriptionChangeUpdate(state="applied"),
            )

        return BillingEventResult(handled=True, action=action)

    def _handle_customer_upserted(self, event: BillingEvent) -> BillingEventResult:
        if event.customer and event.customer.provider_customer_id:
            uid = self._resolve_account_id(event)
            if uid:
                self._store.upsert_billing_customer(
                    event.provider,
                    event.customer.provider_customer_id,
                    uid,
                    event.customer.email,
                )
        action = "customer_created" if event.event_type == BillingEventType.customer_created else "customer_updated"
        return BillingEventResult(handled=True, action=action)

    def _handle_customer_deleted(self, event: BillingEvent) -> BillingEventResult:
        if event.customer and event.customer.provider_customer_id:
            uid = self._resolve_account_id(event)
            if uid and self._provisioning is not None:
                self._revoke_subscription(uid)
        return BillingEventResult(handled=True, action="customer_deleted")

    def _handle_checkout_completed(self, event: BillingEvent) -> BillingEventResult:
        if event.customer and event.customer.provider_customer_id:
            uid = self._resolve_account_id(event)
            if uid:
                self._store.upsert_billing_customer(
                    event.provider,
                    event.customer.provider_customer_id,
                    uid,
                    event.customer.email,
                )
        if event.subscription:
            return self._handle_subscription_created(event)
        self._update_checkout_intent_from_event(event, "completed")
        return BillingEventResult(handled=True, action="checkout_completed")

    def _handle_subscription_created(self, event: BillingEvent) -> BillingEventResult:
        uid = self._resolve_account_id(event)
        if not uid:
            return BillingEventResult(handled=False, error="account_not_found")
        if event.customer and event.customer.provider_customer_id:
            self._store.upsert_billing_customer(
                event.provider,
                event.customer.provider_customer_id,
                uid,
                event.customer.email,
            )
        if not event.subscription or not event.subscription.provider_subscription_id:
            return BillingEventResult(handled=False, error="no_subscription_data")

        sub_id = event.subscription.provider_subscription_id
        existing = self._store.get_billing_subscription(event.provider, sub_id)

        blocking_statuses = {"active", "trialing", "past_due", "incomplete"}
        all_user_subs = (
            self._store.get_user_subscriptions(uid)
            if (event.subscription.status or BillingSubscriptionStatus.incomplete) in blocking_statuses
            else []
        )
        existing_for_provider = next(
            (
                s
                for s in all_user_subs
                if s.provider == event.provider
                and s.provider_subscription_id != sub_id
                and s.status in blocking_statuses
            ),
            None,
        )
        if existing_for_provider is not None:
            self._store.record_subscription_conflict(
                BillingSubscriptionConflictCreate(
                    user_id=uid,
                    provider=event.provider,
                    duplicate_subscription_id=sub_id,
                    existing_subscription_id=(existing_for_provider.provider_subscription_id),
                    event_id=event.event_id,
                    metadata=event.metadata or {},
                )
            )
            return BillingEventResult(handled=False, error="subscription_conflict")

        _, offer_key, plan_key, offer_id = self._offer_for_event(event, existing is None, uid)
        st = event.subscription.status.value if event.subscription.status else None
        subscription_state = self._subscription_state(
            event,
            uid,
            existing,
            status=st,
            cancel_at_period_end=event.subscription.cancel_at_period_end,
            offer_key=offer_key if offer_key is not None else (existing.offer_key if existing else None),
            offer_id=offer_id if offer_id is not None else (existing.offer_id if existing else None),
            plan_key=plan_key if plan_key is not None else (existing.plan if existing else None),
        )
        try:
            self._store.upsert_billing_subscription(subscription_state)
        except StoreError as exc:
            if not exc.details or exc.details.get("reason") != "blocking_subscription_conflict":
                raise
            concurrent = next(
                (
                    s
                    for s in self._store.get_user_subscriptions(uid)
                    if s.provider == event.provider
                    and s.provider_subscription_id != sub_id
                    and s.status in blocking_statuses
                ),
                None,
            )
            if concurrent is None:
                raise
            self._store.record_subscription_conflict(
                BillingSubscriptionConflictCreate(
                    user_id=uid,
                    provider=event.provider,
                    duplicate_subscription_id=sub_id,
                    existing_subscription_id=(concurrent.provider_subscription_id),
                    event_id=event.event_id,
                    metadata=event.metadata or {},
                )
            )
            return BillingEventResult(handled=False, error="subscription_conflict")

        outcome = self._reconcile_subscription_event(uid, event, subscription_state)
        if outcome == "stale":
            return BillingEventResult(
                handled=True,
                action="stale_subscription_event",
                subscription_id=sub_id,
            )
        if st in ("active", "trialing"):
            self._update_checkout_intent_from_event(event, "completed")

        return BillingEventResult(
            handled=True,
            action="subscription_created",
            subscription_id=sub_id,
        )

    def _handle_subscription_updated(self, event: BillingEvent) -> BillingEventResult:
        return self._apply_subscription_event(
            event,
            status=event.subscription.status.value if event.subscription and event.subscription.status else None,
            cancel_at_period_end=event.subscription.cancel_at_period_end if event.subscription else None,
            action="subscription_updated",
        )

    def _handle_subscription_activated(self, event: BillingEvent) -> BillingEventResult:
        return self._apply_subscription_event(
            event,
            status="active",
            action="subscription_activated",
        )

    def _handle_subscription_renewed(self, event: BillingEvent) -> BillingEventResult:
        existing = (
            self._store.get_billing_subscription(event.provider, event.subscription.provider_subscription_id)
            if event.subscription
            else None
        )
        result = self._apply_subscription_event(
            event,
            status="active",
            action="subscription_renewed",
        )
        financial_grant = (
            (event.provider == "stripe" and event.event_type == BillingEventType.invoice_paid)
            or (event.provider in {"dodo", "paddle"} and event.event_type == BillingEventType.payment_succeeded)
            or event.provider not in {"stripe", "dodo", "paddle"}
        )
        if (
            result.handled
            and financial_grant
            and (result.action != "stale_subscription_event" or event.payment or event.invoice)
        ):
            offer, _, _, _ = self._offer_for_event(event, existing is None)
            self._grant_subscription_cycle(event, offer)
        return result

    def _handle_subscription_plan_changed(self, event: BillingEvent) -> BillingEventResult:
        st = event.subscription.status.value if event.subscription and event.subscription.status else "active"
        return self._apply_subscription_event(
            event,
            status=st,
            action="plan_changed",
        )

    def _handle_cancellation_scheduled(self, event: BillingEvent) -> BillingEventResult:
        return self._apply_subscription_event(
            event,
            cancel_at_period_end=True,
            resolve_offers=False,
            action="cancellation_scheduled",
        )

    def _handle_cancellation_unscheduled(self, event: BillingEvent) -> BillingEventResult:
        return self._apply_subscription_event(
            event,
            cancel_at_period_end=False,
            resolve_offers=False,
            action="cancellation_unscheduled",
        )

    def _handle_subscription_canceled(self, event: BillingEvent) -> BillingEventResult:
        uid = self._resolve_account_id(event)
        if not uid:
            return BillingEventResult(handled=False, error="account_not_found")
        if not event.subscription or not event.subscription.provider_subscription_id:
            return BillingEventResult(handled=False, error="no_subscription_data")

        sub_id = event.subscription.provider_subscription_id
        existing = self._store.get_billing_subscription(event.provider, sub_id)
        offer = None
        offer_key = None
        plan_key = None
        offer_id = None
        if existing is None:
            offer, offer_key, plan_key, offer_id = self._offer_for_event(event, True, uid)
            if not offer_id:
                raise StoreError(
                    "cannot persist cancellation for unknown subscription "
                    f"{event.provider}/{sub_id}: offer could not be resolved",
                    retryable=True,
                    details={"provider": event.provider, "provider_subscription_id": sub_id},
                )

        subscription_state = self._subscription_state(
            event,
            uid,
            existing,
            status="canceled",
            cancel_at_period_end=(
                event.subscription.cancel_at_period_end if event.subscription.cancel_at_period_end is not None else True
            ),
            offer_key=offer_key if offer_key is not None else (existing.offer_key if existing else None),
            offer_id=offer_id if offer_id is not None else (existing.offer_id if existing else None),
            plan_key=plan_key if plan_key is not None else (existing.plan if existing else None),
            interval=offer.interval if offer is not None else None,
            interval_count=offer.interval_count if offer is not None else None,
        )
        self._store.upsert_billing_subscription(subscription_state)
        outcome = self._reconcile_subscription_event(uid, event, subscription_state)
        if outcome == "stale":
            return BillingEventResult(handled=True, action="stale_subscription_event")
        return BillingEventResult(handled=True, action="subscription_canceled")

    def _handle_subscription_expired(self, event: BillingEvent) -> BillingEventResult:
        if event.subscription:
            cot = (
                event.subscription.cancel_at_period_end if event.subscription.cancel_at_period_end is not None else True
            )
        else:
            cot = None
        return self._apply_subscription_event(
            event,
            status="expired",
            cancel_at_period_end=cot,
            resolve_offers=False,
            action="subscription_expired",
        )

    def _handle_subscription_paused(self, event: BillingEvent) -> BillingEventResult:
        return self._apply_subscription_event(
            event,
            status="paused",
            resolve_offers=False,
            action="subscription_paused",
        )

    def _handle_subscription_resumed(self, event: BillingEvent) -> BillingEventResult:
        return self._apply_subscription_event(
            event,
            status="active",
            cancel_at_period_end=False,
            action="subscription_resumed",
        )

    def _handle_trial_will_end(self, event: BillingEvent) -> BillingEventResult:
        self._resolve_account_id(event)
        return BillingEventResult(handled=True, action="trial_will_end_notified")

    def _handle_invoice_document(self, event: BillingEvent) -> BillingEventResult:
        if event.invoice is None:
            return BillingEventResult(handled=False, error="no_invoice_data")
        uid = self._resolve_account_id(event)
        if not uid:
            return BillingEventResult(handled=False, error="account_not_found")
        invoice = event.invoice
        self._store.upsert_billing_invoice(
            BillingInvoiceUpsert(
                provider=event.provider,
                provider_invoice_id=invoice.provider_invoice_id,
                provider_subscription_id=event.subscription.provider_subscription_id if event.subscription else None,
                user_id=uid,
                status=invoice.status,
                amount_paid_minor=invoice.amount_paid_minor,
                amount_due_minor=invoice.amount_due_minor,
                currency=invoice.currency,
                period_start=invoice.period_start,
                period_end=invoice.period_end,
                provider_updated_at=event.occurred_at,
                metadata=event.metadata,
            )
        )
        return BillingEventResult(handled=True, action=event.event_type.value.replace(".", "_"))

    def _handle_invoice_paid(self, event: BillingEvent) -> BillingEventResult:
        if event.invoice is None:
            return BillingEventResult(handled=False, error="no_invoice_data")
        uid = self._resolve_account_id(event)
        if not uid:
            return BillingEventResult(handled=False, error="account_not_found")
        renewal_result = (
            self._handle_subscription_renewed(event)
            if event.subscription and event.subscription.cycle_payment is not False
            else BillingEventResult(handled=True, action="invoice_paid")
        )
        if not renewal_result.handled:
            return renewal_result
        if uid:
            self._store.upsert_billing_invoice(
                BillingInvoiceUpsert(
                    provider=event.provider,
                    provider_invoice_id=event.invoice.provider_invoice_id,
                    provider_subscription_id=(
                        event.subscription.provider_subscription_id if event.subscription else None
                    ),
                    user_id=uid,
                    status=event.invoice.status,
                    amount_paid_minor=event.invoice.amount_paid_minor,
                    amount_due_minor=event.invoice.amount_due_minor,
                    currency=event.invoice.currency,
                    period_start=event.invoice.period_start,
                    period_end=event.invoice.period_end,
                    provider_updated_at=event.occurred_at,
                    metadata=event.metadata,
                )
            )
        if event.subscription is None or event.subscription.cycle_payment is not False:
            self._update_checkout_intent_from_event(event, "completed")
        return renewal_result

    @staticmethod
    def _payment_credits_per_unit(provider: str, amount: Decimal) -> str:
        if provider not in {"dodo", "paddle"}:
            return str(amount)
        result = format(amount, "f")
        return result.rstrip("0").rstrip(".") if "." in result else result

    def _handle_payment_succeeded(self, event: BillingEvent) -> BillingEventResult:
        if not event.payment:
            return BillingEventResult(handled=False, error="no_payment_data")

        uid = self._resolve_account_id(event)
        if not uid:
            return BillingEventResult(handled=False, error="account_not_found")

        topup_config, charge_amount, error = self._resolve_paid_topup(event, uid)
        if error:
            return BillingEventResult(handled=False, error=error)

        payment_id: str | None = None
        subscription = event.subscription if event.payment.purpose == "subscription" else None
        invoice_id = event.invoice.provider_invoice_id if event.invoice else event.payment.provider_payment_id
        if uid:
            payment_metadata: dict | None = None
            if topup_config and event.payment.purpose == "credit_topup":
                payment_metadata = {
                    "credits_per_unit": self._payment_credits_per_unit(event.provider, topup_config.credits_per_unit),
                }
            payment_id = self._store.upsert_billing_payment(
                BillingPaymentUpsert(
                    billing_event_id=event.billing_event_id,
                    provider=event.provider,
                    provider_payment_id=event.payment.provider_payment_id,
                    provider_invoice_id=invoice_id if subscription else None,
                    topup_id=topup_config.topup_id if topup_config else None,
                    user_id=uid,
                    amount_minor=event.payment.amount_minor,
                    tax_minor=event.payment.tax_minor,
                    currency=event.payment.currency,
                    purpose=event.payment.purpose,
                    status=event.payment.status,
                    provider_updated_at=event.occurred_at,
                    metadata=payment_metadata,
                )
            )
            payment = self._store.get_billing_payment(event.provider, event.payment.provider_payment_id)
            if payment is None:
                return BillingEventResult(handled=False, error="payment_not_found")
            if payment.status != "succeeded":
                return BillingEventResult(handled=True, action="stale_payment_event")

        if topup_config and event.payment.purpose == "credit_topup":
            # A Paddle checkout may create the customer only at payment time.
            # Binding here shares the verified receipt and credit transaction.
            if event.provider == "paddle" and event.customer and event.customer.provider_customer_id:
                self._store.upsert_billing_customer(
                    event.provider, event.customer.provider_customer_id, uid, event.customer.email
                )
            result = self._post_topup_payment(event, payment_id, charge_amount, topup_config)
            if result is not None:
                return result

        if subscription and uid:
            if subscription.cycle_payment is not False:
                renewal_result = self._handle_subscription_renewed(event)
                if not renewal_result.handled:
                    return renewal_result
            self._store.upsert_billing_invoice(
                BillingInvoiceUpsert(
                    provider=event.provider,
                    provider_invoice_id=invoice_id,
                    provider_subscription_id=subscription.provider_subscription_id,
                    user_id=uid,
                    status="paid",
                    amount_paid_minor=event.payment.amount_minor + event.payment.tax_minor,
                    amount_due_minor=event.payment.amount_minor + event.payment.tax_minor,
                    currency=event.payment.currency,
                    period_start=subscription.period_start,
                    period_end=subscription.period_end,
                    provider_updated_at=event.occurred_at,
                    metadata=event.metadata,
                )
            )

        if event.subscription is None or event.subscription.cycle_payment is not False:
            self._update_checkout_intent_from_event(event, "completed")

        return BillingEventResult(handled=True, action="payment_succeeded")

    def _resolve_paid_topup(self, event: BillingEvent, uid: str) -> tuple[BillingTopupResult | None, int, str | None]:
        payment = event.payment
        if payment is None:
            return None, 0, "no_payment_data"
        amount = payment.amount_minor
        if payment.purpose != "credit_topup":
            return None, amount, None
        intent_id = event.metadata.get("checkout_intent_id") if event.metadata else None
        attempt_id = event.metadata.get("auto_recharge_attempt_id") if event.metadata else None
        if (intent_id is not None and not isinstance(intent_id, str)) or (
            attempt_id is not None and not isinstance(attempt_id, str)
        ):
            return None, amount, "invalid_checkout_intent"
        if not payment.refs:
            return None, amount, "topup_reference_unresolved"
        topup = self._store.resolve_credit_topup(
            event.provider,
            product_id=payment.refs.product_id,
            price_id=payment.refs.price_id,
            checkout_intent_id=intent_id,
            subject_id=uid,
            provider_payment_id=payment.provider_payment_id,
            recharge_attempt_id=attempt_id,
            billing_event_id=event.billing_event_id,
            lookup_key=payment.refs.lookup_key,
        )
        if not topup:
            return None, amount, "topup_reference_unresolved"
        if payment.currency != topup.currency:
            return None, amount, "topup_currency_mismatch"
        if topup.tax_behavior == "inclusive":
            amount += payment.tax_minor
        if not topup.min_amount_minor <= amount <= topup.max_amount_minor:
            return None, amount, "topup_amount_out_of_bounds"
        if self._store.compute_topup_credits(amount, topup) <= 0:
            return None, amount, "invalid_topup_quantity"
        return topup, amount, None

    def _post_topup_payment(
        self, event: BillingEvent, payment_id: str | None, amount: int, topup: BillingTopupResult
    ) -> BillingEventResult | None:
        if not payment_id or not event.payment:
            return BillingEventResult(handled=False, error="payment_not_found")
        quantity = amount // topup.amount_minor
        posting = self._store.grant_billing_credit(
            BillingCreditGrantCreate(
                payment_id=payment_id,
                topup_id=topup.topup_id,
                configured_credits=topup.credits_per_unit,
                quantity=quantity,
                billing_event_id=event.billing_event_id,
            )
        )
        if posting.error_code:
            return BillingEventResult(handled=False, error=posting.error_code)
        self._store.update_auto_recharge_attempt_by_provider_payment(
            AutoRechargeProviderPaymentUpdate(
                provider=event.provider, provider_payment_id=event.payment.provider_payment_id, state="succeeded"
            )
        )
        return None

    def _handle_payment_failed(self, event: BillingEvent) -> BillingEventResult:
        if event.payment is None and event.invoice is None:
            return BillingEventResult(handled=False, error="no_payment_data")
        uid = self._resolve_account_id(event)
        if not uid:
            return BillingEventResult(handled=False, error="account_not_found")
        if uid and event.payment:
            self._store.upsert_billing_payment(
                BillingPaymentUpsert(
                    provider=event.provider,
                    provider_payment_id=event.payment.provider_payment_id,
                    user_id=uid,
                    amount_minor=event.payment.amount_minor,
                    tax_minor=event.payment.tax_minor,
                    currency=event.payment.currency,
                    purpose=event.payment.purpose,
                    status=event.payment.status,
                    provider_updated_at=event.occurred_at,
                )
            )
            payment = self._store.get_billing_payment(event.provider, event.payment.provider_payment_id)
            if payment is None:
                return BillingEventResult(handled=False, error="payment_not_found")
            if payment.status not in {"failed", "canceled"} or (
                datetime.fromisoformat(payment.provider_updated_at) > datetime.fromisoformat(event.occurred_at)
            ):
                return BillingEventResult(handled=True, action="stale_payment_event")
        if event.payment:
            self._store.update_auto_recharge_attempt_by_provider_payment(
                AutoRechargeProviderPaymentUpdate(
                    provider=event.provider,
                    provider_payment_id=event.payment.provider_payment_id,
                    state="failed",
                    failure_code="provider_payment_failed",
                )
            )
        if uid and event.subscription and event.subscription.cycle_payment is not False:
            existing = self._store.get_billing_subscription(event.provider, event.subscription.provider_subscription_id)
            grace_base = datetime.fromisoformat(event.occurred_at)
            grace_ends_at = (grace_base + timedelta(milliseconds=self._past_due_grace_period_ms)).isoformat()
            state = self._subscription_state(
                event,
                uid,
                existing,
                status="past_due",
                grace_ends_at=grace_ends_at,
            ).model_copy(update={"grace_expired_at": None})
            self._store.upsert_billing_subscription(state)
            if self._reconcile_subscription_event(uid, event, state) == "stale":
                return BillingEventResult(handled=True, action="stale_subscription_event")
        if event.subscription is None or event.subscription.cycle_payment is not False:
            self._update_checkout_intent_from_event(event, "failed")
        return BillingEventResult(handled=True, action="payment_failed_recorded")

    def _handle_refund_created(self, event: BillingEvent) -> BillingEventResult:
        if event.refund is None:
            return BillingEventResult(handled=False, error="no_refund_data")
        uid = self._resolve_account_id(event)
        if not uid:
            return BillingEventResult(handled=False, error="account_not_found")
        refund = event.refund
        action = self._store.upsert_billing_refund(
            BillingRefundUpsert(
                provider=event.provider,
                provider_refund_id=refund.provider_refund_id,
                provider_payment_id=refund.provider_payment_id,
                user_id=uid,
                amount_minor=refund.amount_minor,
                currency=refund.currency,
                reason=refund.reason,
                status=refund.status,
                provider_updated_at=event.occurred_at,
                metadata=event.metadata,
            )
        )
        if action == "refund_grant_not_found":
            return BillingEventResult(handled=False, error=action)
        return BillingEventResult(handled=True, action=action)

    def _handle_dispute_created(self, event: BillingEvent) -> BillingEventResult:
        if event.dispute is None:
            return BillingEventResult(handled=False, error="no_dispute_data")
        self._store.upsert_billing_dispute(
            BillingDisputeUpsert(
                provider=event.provider,
                provider_dispute_id=event.dispute.provider_dispute_id,
                provider_payment_id=event.dispute.provider_payment_id,
                status=event.dispute.status,
                reason=event.dispute.reason,
                provider_updated_at=event.occurred_at,
                metadata=event.metadata,
            )
        )
        return BillingEventResult(handled=True, action="dispute_recorded")

    def _handle_dispute_closed(self, event: BillingEvent) -> BillingEventResult:
        if event.dispute is None:
            return BillingEventResult(handled=False, error="no_dispute_data")
        self._store.upsert_billing_dispute(
            BillingDisputeUpsert(
                provider=event.provider,
                provider_dispute_id=event.dispute.provider_dispute_id,
                provider_payment_id=event.dispute.provider_payment_id,
                status=event.dispute.status,
                reason=event.dispute.reason,
                provider_updated_at=event.occurred_at,
                metadata=event.metadata,
            )
        )
        return BillingEventResult(handled=True, action="dispute_closed")

    def _subscription_plan_anchor(
        self,
        uid: str,
        event: BillingEvent,
        *,
        preserve_allowance_anchor: bool = False,
        preserved_allowance_anchor: datetime | str | None = None,
    ) -> datetime | None:
        period_start: datetime | None = None
        if preserve_allowance_anchor:
            if preserved_allowance_anchor:
                try:
                    anchor = (
                        preserved_allowance_anchor
                        if isinstance(preserved_allowance_anchor, datetime)
                        else datetime.fromisoformat(preserved_allowance_anchor)
                    )
                    if anchor.tzinfo is None:
                        anchor = anchor.replace(tzinfo=UTC)
                    period_start = datetime.now(UTC) if anchor > datetime.now(UTC) else anchor
                except (ValueError, TypeError):
                    period_start = None
        elif event.subscription:
            ps = event.subscription.period_start
            if ps:
                try:
                    period_start = datetime.fromisoformat(ps)
                except (ValueError, TypeError):
                    self._logger.warn(
                        "invalid period_start timestamp; using now()",
                        {"period_start": ps, "user_id": uid},
                    )
                    period_start = None
        return period_start

    def _reconcile_subscription_event(
        self,
        uid: str,
        event: BillingEvent,
        expected: BillingSubscriptionState,
        *,
        preserve_allowance_anchor: bool = False,
        preserved_allowance_anchor: datetime | str | None = None,
    ) -> SubscriptionEntitlementOutcome:
        if event.subscription is None or event.billing_event_id is None:
            raise StoreError(
                "subscription reconciliation requires a claimed billing event",
                indeterminate=True,
                details={"provider": event.provider, "provider_event_id": event.event_id},
            )

        persisted = self._store.get_billing_subscription(
            event.provider,
            event.subscription.provider_subscription_id,
        )
        if persisted is None or persisted.subscription_id is None:
            raise StoreError(
                "subscription reconciliation requires persisted subscription identity",
                indeterminate=True,
                details={
                    "provider": event.provider,
                    "provider_subscription_id": event.subscription.provider_subscription_id,
                },
            )

        apply_entitlement = self._provisioning is not None and self._auto_select_entitlement_source
        plan_assigned_at = self._subscription_plan_anchor(
            uid,
            event,
            preserve_allowance_anchor=preserve_allowance_anchor,
            preserved_allowance_anchor=preserved_allowance_anchor,
        )
        outcome = self._store.reconcile_subscription_entitlement(
            uid,
            persisted.subscription_id,
            event.billing_event_id,
            expected.status,
            expected.provider_updated_at,
            plan_assigned_at,
            apply_entitlement,
            f"subscription_{expected.status.value}",
        )
        self._logger.info(
            "reconciled subscription entitlement",
            {
                "apply_entitlement": apply_entitlement,
                "outcome": outcome,
                "provider": event.provider,
                "provider_subscription_id": event.subscription.provider_subscription_id,
                "user_id": uid,
            },
        )
        return outcome

    def _grant_subscription_cycle(self, event: BillingEvent, offer: BillingOfferResult | None) -> None:
        if not event.billing_event_id or not event.subscription:
            return

        subscription = self._store.get_billing_subscription(
            event.provider,
            event.subscription.provider_subscription_id,
        )
        if not subscription or not subscription.subscription_id:
            raise StoreError(
                "subscription cycle grant requires a persisted subscription",
                indeterminate=True,
                details={
                    "provider": event.provider,
                    "provider_subscription_id": event.subscription.provider_subscription_id,
                },
            )

        grant = offer.grant if offer else None
        credits = (
            (grant.credits if grant and grant.mode == "cycle_grant" else None)
            if offer
            else subscription.cycle_grant_credits
        )
        if not credits or Decimal(str(credits)) <= 0:
            return

        payment = (
            self._store.get_billing_payment(event.provider, event.payment.provider_payment_id)
            if event.payment
            else None
        )
        payment_id = payment.id if payment else None
        posting = self._store.grant_billing_credit(
            BillingCreditGrantCreate(
                payment_id=payment_id,
                subscription_id=subscription.subscription_id,
                configured_credits=Decimal(str(credits)),
                quantity=1,
                billing_event_id=event.billing_event_id,
            )
        )
        if posting.error_code:
            raise StoreError(f"subscription cycle grant failed: {posting.error_code}")

    def _revoke_subscription(self, uid: str) -> None:
        if self._provisioning is None:
            return
        self._provisioning.unset_user_plan(uid)
        self._logger.info("revoked plan", {"user_id": uid})

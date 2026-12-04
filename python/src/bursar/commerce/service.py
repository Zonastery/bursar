from __future__ import annotations

import hashlib
import json
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Any, Literal, Protocol, cast

from pydantic import ValidationError

from bursar.billing.auto_recharge_service import AutoRechargeProcessResult
from bursar.billing.contracts import (
    BillingEventSink,
    BillingSubscriptionChangeUpdate,
    CheckoutIntentCreate,
    CheckoutIntentUpdate,
)
from bursar.billing.types import (
    BillingAutoRechargeProfile,
    BillingAutoRechargeStatus,
    BillingCustomerInfo,
    BillingCustomerRecord,
    BillingEvent,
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
    CheckoutIntent,
    CheckoutIntentStatus,
)
from bursar.commerce.errors import (
    ActiveSubscriptionError,
    CheckoutCompletedError,
    CheckoutConflictError,
    CommerceResourceNotFoundError,
    CoreBillingDataUnavailableError,
    InvalidOfferQuantityError,
    ProviderCapabilityNotSupportedError,
    ProviderSelectionError,
    QuoteChangedError,
    UnknownOfferError,
)
from bursar.commerce.plan_change import classify_subscription_change
from bursar.commerce.provider_registry import CommerceProviderRegistry
from bursar.commerce.types import (
    AccountAllowanceOverview,
    AccountCommerceOverview,
    AccountCreditDisplay,
    AccountCreditOverview,
    AccountSubscriptionSummary,
    AutoRechargeInput,
    BillingDocumentInvoiceRef,
    BillingDocumentLedgerRef,
    BillingDocumentRef,
    CancelAllSubscriptionsResult,
    CancelSubscriptionResult,
    CheckoutStatusResult,
    CommerceCheckoutStatus,
    CommerceOptions,
    CommerceProviderFactoryContext,
    CommerceSectionAvailability,
    CommerceWebhookResult,
    ConfirmPlanChangeResult,
    CreateCheckoutInput,
    CreateCheckoutResult,
    CreditSpendSource,
    NormalizedPendingPlanChange,
    PlanChangePreviewResult,
    SubscriptionCommandResult,
)
from bursar.config import (
    CustomObjectReference,
    DodoProductReference,
    StripePriceReference,
    SubscriptionOffer,
    TopupOffer,
    load_config_from_dict,
    resolve_provider_id,
)
from bursar.config.availability import offer_is_available
from bursar.config.types import BursarConfig, CommerceOffer, ProviderReference, SubscriptionChangePolicy
from bursar.credits.types import (
    AllowanceResult,
    AvailableResult,
    BalanceResult,
    BucketBalancesResult,
    GetUserPlanResult,
    LedgerEntry,
    LedgerPage,
    UsageChargePage,
)
from bursar.errors import ProviderResponseError, StoreError
from bursar.providers.types import (
    ChangePlanLineItem,
    ChangePlanParams,
    ChangePlanPreview,
    CheckoutParams,
    CheckoutStatusProvider,
    CheckoutTrial,
    CustomerPortalProvider,
    InvoiceDocumentReference,
    InvoiceUrlProvider,
    PaymentMethodSetupParams,
    PaymentMethodSetupProvider,
    PaymentMethodsProvider,
    PaymentProvider,
    PlanChangePreviewProvider,
    PlanChangeProvider,
    PortalParams,
    PreviewChangePlanParams,
    ProviderOperationOutcomeUnknownError,
    ProviderUrlResult,
    ScheduledPlanChangeCancellationProvider,
    SubscriptionCancellationProvider,
    SubscriptionReactivationProvider,
    UpdatePaymentMethodParams,
    UpdatePaymentMethodProvider,
    WebhookRequest,
)
from bursar.shared.diagnostics import persisted_diagnostic_summary
from bursar.shared.idempotency import require_stable_key, scope_stable_key
from bursar.shared.logger import NormalizedLogger, normalize_logger
from bursar.shared.provider_rejection import is_definitive_provider_rejection

_TERMINAL_CHECKOUT_STATUSES = {
    "failed",
    "cancelled",
    "requires_payment_method",
}
_CURRENT_SUBSCRIPTION_STATUSES = {"active", "trialing", "past_due", "incomplete"}
_BLOCKING_SUBSCRIPTION_STATUSES = {"active", "trialing", "past_due", "incomplete"}
_TERMINAL_SUBSCRIPTION_STATUSES = {"canceled", "unpaid", "paused", "incomplete_expired", "expired"}
_DEFAULT_PREFERENCES = {
    "auto_recharge": False,
    "overage_protection": True,
    "email_notifications": True,
    "usage_alerts": True,
    "invoice_reminders": False,
}


def _js_decimal_string(value: Decimal) -> str:
    if not value:
        return "0"
    with localcontext() as context:
        context.prec = 50
        normalized = value.normalize()
        exponent = normalized.adjusted()
        if -6 <= exponent < 21:
            return format(normalized, "f")
        mantissa = normalized.scaleb(-exponent).normalize()
        return f"{format(mantissa, 'f')}e{'+' if exponent >= 0 else ''}{exponent}"


def _js_json_bytes(value: object) -> bytes:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return "".join(f"\\u{ord(ch):04x}" if 0xD800 <= ord(ch) <= 0xDFFF else ch for ch in text).encode()


def _require_capability[Capability](value: Capability | None, message: str) -> Capability:
    if value is None:
        raise CoreBillingDataUnavailableError(message)
    return value


class _CommerceAutoRechargePort(Protocol):
    async def get_status(
        self,
        user_id: str,
        provider: PaymentProvider,
    ) -> BillingAutoRechargeStatus | None: ...

    async def enable(
        self,
        user_id: str,
        provider: PaymentProvider,
        *,
        balance: Decimal,
        return_url: str | None,
    ) -> BillingAutoRechargeStatus | None: ...

    def disable(self, user_id: str) -> None: ...

    async def retry(
        self,
        user_id: str,
        provider: PaymentProvider,
        *,
        balance: Decimal,
        return_url: str | None,
    ) -> AutoRechargeProcessResult: ...

    async def process_if_needed(
        self,
        user_id: str,
        provider: PaymentProvider,
        *,
        balance: Decimal,
        return_url: str | None,
    ) -> AutoRechargeProcessResult: ...


class _CommerceBillingPort(BillingEventSink, Protocol):
    @property
    def auto_recharge(self) -> _CommerceAutoRechargePort: ...

    def get_active_catalog_document(self) -> dict[str, Any] | None: ...

    def get_active_catalog_revision(self) -> tuple[str, dict[str, Any]] | None:
        raise NotImplementedError

    def get_user_subscription(self, account_id: str, /) -> BillingSubscriptionState | None: ...

    def get_active_subscription(self, account_id: str, /) -> BillingSubscriptionState | None: ...

    def get_blocking_subscription(self, account_id: str, /) -> BillingSubscriptionState | None: ...

    def list_cancellable_subscriptions(self, account_id: str, /) -> list[BillingSubscriptionState]: ...

    def get_customer_by_user_id(
        self,
        account_id: str,
        provider: str | None = None,
        /,
    ) -> BillingCustomerRecord | None: ...

    def create_or_get_checkout_intent(self, input: CheckoutIntentCreate, /) -> CheckoutIntent: ...

    def update_checkout_intent(self, id: str, update: CheckoutIntentUpdate, /) -> None: ...

    def get_checkout_intent(self, id: str, subject_id: str, /) -> CheckoutIntent | None: ...

    def find_checkout_intent(
        self, subject_id: str, operation_key: str, provider: str | None = None, /
    ) -> tuple[CheckoutIntent, dict] | None:
        raise NotImplementedError

    def upsert_customer(
        self,
        provider: str,
        provider_customer_id: str,
        user_id: str,
        email: str | None = None,
        /,
    ) -> None: ...

    def resolve_offer(
        self,
        provider: str,
        product_id: str | None = None,
        price_id: str | None = None,
        /,
    ) -> BillingOfferResult | None: ...

    def resolve_offer_by_lookup(self, provider: str, lookup_key: str, /) -> BillingOfferResult | None: ...

    def find_billing_subscription_change(
        self, provider: str, provider_subscription_id: str, operation_key: str, /
    ) -> BillingSubscriptionChange | None: ...

    def get_open_billing_subscription_change(
        self,
        provider: str,
        provider_subscription_id: str,
        /,
    ) -> BillingSubscriptionChange | None: ...

    def create_billing_subscription_change(
        self,
        input: BillingSubscriptionChangeInput,
        /,
    ) -> BillingSubscriptionChange: ...

    def update_billing_subscription_change(
        self,
        id: str,
        update: BillingSubscriptionChangeUpdate,
        /,
    ) -> None: ...

    def get_user_preferences(self, account_id: str, /) -> BillingPreferences | None: ...

    def update_user_preferences(self, prefs: BillingPreferences, /) -> None: ...

    def list_billing_invoices(
        self, account_id: str, /, *, limit: int = 100, cursor: BillingInvoiceCursor | None = None
    ) -> BillingInvoicePage: ...

    def has_billing_invoice(self, account_id: str, provider: str, invoice_id: str, /) -> bool: ...

    def get_billing_payment(self, provider: str, provider_payment_id: str, /) -> BillingPaymentRecord | None: ...

    def get_auto_recharge_profile(self, account_id: str, /) -> BillingAutoRechargeProfile | None: ...


class _CommerceCreditsPort(Protocol):
    def get_balance(self, account_id: str, /) -> BalanceResult: ...

    def get_available(self, account_id: str, /) -> AvailableResult: ...

    def get_bucket_balances(self, account_id: str, /) -> BucketBalancesResult: ...

    def get_user_plan(self, account_id: str, /) -> GetUserPlanResult: ...

    def check_allowance(self, account_id: str, /) -> AllowanceResult | None: ...

    def list_ledger_entries(self, account_id: str, /, *, limit: int) -> LedgerPage: ...

    def list_usage_charges(
        self,
        account_id: str,
        /,
        *,
        limit: int,
        include_record_only: bool = True,
    ) -> UsageChargePage: ...

    def get_ledger_entry(self, account_id: str, entry_id: str, /) -> LedgerEntry | None: ...


def _external_id(reference: ProviderReference, environment: str | None) -> str:
    if isinstance(reference, StripePriceReference):
        return resolve_provider_id(reference.price_id, environment)
    if isinstance(reference, DodoProductReference):
        return resolve_provider_id(reference.product_id, environment)
    if isinstance(reference, CustomObjectReference):
        return resolve_provider_id(reference.external_id, environment)
    raise UnknownOfferError("Unsupported provider reference")


def _replace_intent(url: str, intent_id: str) -> str:
    return url.replace("{intentId}", intent_id)


def _status_value(value: Any) -> str:
    return str(getattr(value, "value", value))


def _line_item_dict(item: ChangePlanLineItem) -> dict[str, Any]:
    return {
        "productId": item.product_id,
        "unitPrice": item.unit_price,
        "quantity": item.quantity,
        "prorationFactor": item.proration_factor,
        "currency": item.currency.upper(),
        "tax": item.tax,
        "subtotal": item.subtotal,
    }


def _quote_fingerprint(preview: ChangePlanPreview) -> str:
    financial = {
        "totalAmount": preview.total_amount,
        "settlementAmount": preview.settlement_amount,
        "currency": preview.currency.upper(),
        "recurringAmount": preview.recurring_amount,
        "recurringCurrency": (preview.recurring_currency.upper() if preview.recurring_currency is not None else None),
        "taxAmount": preview.tax_amount,
        "customerCredits": preview.customer_credits,
        "nextBillingDate": preview.next_billing_date,
        "lineItems": [_line_item_dict(item) for item in (preview.line_items or [])],
    }
    encoded = json.dumps(financial, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _plan_change_provider_args(
    policy: SubscriptionChangePolicy,
) -> tuple[str, str]:
    return (
        "next_billing_date" if policy.effective == "renewal" else "immediately",
        "do_not_bill" if policy.proration == "none" else "prorated_immediately",
    )


class CommerceAutoRecharge:
    def __init__(self, commerce: CommerceService) -> None:
        self._commerce = commerce

    async def get_status(self, account_id: str) -> BillingAutoRechargeStatus | None:
        provider = await self._commerce.provider_for_account(account_id)
        return await self._commerce.billing.auto_recharge.get_status(
            account_id,
            provider,
        )

    async def enable(self, input: AutoRechargeInput) -> BillingAutoRechargeStatus | None:
        provider = await self._commerce.provider_for_account(input.account_id)
        balance = self._commerce.credits.get_balance(input.account_id)
        return await self._commerce.billing.auto_recharge.enable(
            input.account_id,
            provider,
            balance=balance.balance,
            return_url=input.return_url,
        )

    def disable(self, account_id: str) -> None:
        self._commerce.billing.auto_recharge.disable(account_id)

    async def retry(self, input: AutoRechargeInput) -> BillingAutoRechargeStatus | None:
        provider = await self._commerce.provider_for_account(input.account_id)
        balance = self._commerce.credits.get_balance(input.account_id)
        result = await self._commerce.billing.auto_recharge.retry(
            input.account_id,
            provider,
            balance=balance.balance,
            return_url=input.return_url,
        )
        if result.outcome == "not_configured":
            return None
        return await self._commerce.billing.auto_recharge.get_status(
            input.account_id,
            provider,
        )

    async def process_if_needed(self, input: AutoRechargeInput) -> AutoRechargeProcessResult:
        profile = self._commerce.billing.get_auto_recharge_profile(input.account_id)
        if profile is None or not profile.enabled or profile.state != "active":
            return AutoRechargeProcessResult(outcome="disabled")
        provider = (
            await self._commerce._providers.get(profile.provider)
            if profile.provider
            else await self._commerce.provider_for_account(input.account_id)
        )
        balance = self._commerce.credits.get_balance(input.account_id)
        return await self._commerce.billing.auto_recharge.process_if_needed(
            input.account_id,
            provider,
            balance=balance.balance,
            return_url=input.return_url,
        )


class CommerceService:
    """Framework-independent catalog, billing-state, and provider coordinator."""

    billing: _CommerceBillingPort
    credits: _CommerceCreditsPort
    providers: CommerceProviderRegistry
    auto_recharge: CommerceAutoRecharge
    logger: NormalizedLogger

    def __init__(
        self,
        billing: _CommerceBillingPort,
        credits: _CommerceCreditsPort,
        event_sink: BillingEventSink,
        options: CommerceOptions,
    ) -> None:
        self.billing = billing
        self.credits = credits
        self.options = options
        self.logger = normalize_logger(options.logger)
        self._providers = CommerceProviderRegistry(
            options,
            CommerceProviderFactoryContext(
                tenant_id=options.tenant_id,
                provider_environment=options.provider_environment,
                event_sink=event_sink,
            ),
        )
        self.auto_recharge = CommerceAutoRecharge(self)

    def clear_provider_cache(self) -> None:
        self._providers.clear()

    def _active_config(self) -> BursarConfig:
        raw = self.billing.get_active_catalog_document()
        if raw is None:
            raise CoreBillingDataUnavailableError("The active commerce catalog is unavailable")
        try:
            return load_config_from_dict(raw, self.options.provider_environment)
        except Exception as exc:
            raise CoreBillingDataUnavailableError("The active commerce catalog is invalid") from exc

    def _assert_offer_type(
        self,
        offer: CommerceOffer,
        checkout_type: str | None,
    ) -> None:
        if checkout_type is None:
            return
        expected = TopupOffer if checkout_type == "credit_pack" else SubscriptionOffer
        if not isinstance(offer, expected):
            raise UnknownOfferError(f"Offer is not a {checkout_type} offer")

    def _resolve_offer(
        self,
        *,
        offer_key: str,
        checkout_type: str | None = None,
    ) -> tuple[BursarConfig, str, CommerceOffer]:
        config = self._active_config()
        offer = config.commerce.offers.get(offer_key)
        if offer is None:
            raise UnknownOfferError(f"Unknown offer {offer_key!r}")
        self._assert_offer_type(offer, checkout_type)
        return config, offer_key, offer

    @staticmethod
    def _quantity(offer: CommerceOffer, requested: int | None) -> int:
        if isinstance(offer, SubscriptionOffer):
            if requested is not None and requested != 1:
                raise InvalidOfferQuantityError(
                    "Subscription quantity must be 1",
                    1,
                    1,
                )
            return 1
        quantity = requested if requested is not None else offer.quantity.default
        if quantity < offer.quantity.minimum:
            raise InvalidOfferQuantityError(
                f"Minimum quantity is {offer.quantity.minimum}",
                offer.quantity.minimum,
                offer.quantity.maximum,
            )
        if quantity > offer.quantity.maximum:
            raise InvalidOfferQuantityError(
                f"Maximum quantity is {offer.quantity.maximum}",
                offer.quantity.minimum,
                offer.quantity.maximum,
            )
        return quantity

    async def provider_for_account(
        self,
        account_id: str,
        offer: CommerceOffer | None = None,
    ) -> PaymentProvider:
        subscription = self.billing.get_user_subscription(account_id)
        customer = self.billing.get_customer_by_user_id(
            account_id,
            subscription.provider if subscription else None,
        )
        return await self._providers.select(
            current=(subscription.provider if subscription else customer.provider if customer else None),
            offer=offer,
        )

    def _find_checkout_winner(self, input: CreateCheckoutInput) -> tuple[CheckoutIntent, dict] | None:
        return self.billing.find_checkout_intent(input.subject_id, input.operation_key, input.provider)

    def _checkout_offer(
        self, input: CreateCheckoutInput
    ) -> tuple[tuple[CheckoutIntent, dict] | None, str, CommerceOffer, int, str | None]:
        replay = self._find_checkout_winner(input)
        snapshot = None
        if replay:
            if input.provider and input.provider != replay[0].provider:
                raise CheckoutConflictError("This operation key is already bound to a different checkout request")
            config = load_config_from_dict(replay[1], self.options.provider_environment)
            offer = config.commerce.offers.get(input.offer_key)
            if offer is None:
                raise CheckoutConflictError("This operation key is already bound to a different checkout request")
            try:
                self._assert_offer_type(offer, input.type)
            except UnknownOfferError as exc:
                raise CheckoutConflictError(
                    "This operation key is already bound to a different checkout request"
                ) from exc
            offer_key = input.offer_key
        else:
            revision = self.billing.get_active_catalog_revision()
            if revision is None:
                raise CoreBillingDataUnavailableError("The active commerce catalog is unavailable")
            snapshot, document = revision
            config = load_config_from_dict(document, self.options.provider_environment)
            offer_key = input.offer_key
            offer = config.commerce.offers.get(offer_key)
            if offer is None:
                raise UnknownOfferError(f"Unknown offer {offer_key!r}")
            self._assert_offer_type(offer, input.type)
        try:
            quantity = self._quantity(offer, input.quantity)
        except InvalidOfferQuantityError as exc:
            if replay:
                raise CheckoutConflictError(
                    "This operation key is already bound to a different checkout request"
                ) from exc
            raise
        return replay, offer_key, offer, quantity, snapshot

    async def _existing_checkout_result(
        self, intent: CheckoutIntent, provider: PaymentProvider, offer_key: str
    ) -> CreateCheckoutResult | None:
        if intent.status == CheckoutIntentStatus.completed:
            raise CheckoutCompletedError()
        if intent.status != CheckoutIntentStatus.open:
            raise CheckoutConflictError(
                "This checkout operation is terminal; start a new checkout with a new operation key"
            )
        if datetime.fromisoformat(intent.expires_at) <= datetime.now(UTC):
            self.billing.update_checkout_intent(intent.id, CheckoutIntentUpdate(status="expired"))
            raise CheckoutConflictError(
                "This checkout operation expired; start a new checkout with a new operation key"
            )
        if intent.checkout_url:
            if intent.provider_session_id and isinstance(provider, CheckoutStatusProvider):
                state = await provider.get_checkout_session_status(intent.provider_session_id)
                payment_status = state.payment_status if state else None
                if payment_status == "succeeded":
                    self.billing.update_checkout_intent(intent.id, CheckoutIntentUpdate(status="completed"))
                    raise CheckoutCompletedError()
                if state is not None and payment_status in _TERMINAL_CHECKOUT_STATUSES:
                    self.billing.update_checkout_intent(intent.id, CheckoutIntentUpdate(status="failed"))
                    raise CheckoutConflictError(
                        "This checkout operation is no longer active; start a new checkout with a new operation key"
                    )
            return CreateCheckoutResult(
                intent_id=intent.id,
                url=intent.checkout_url,
                provider=provider.provider,
                offer_key=offer_key,
            )

        return None

    async def _checkout_provider(
        self,
        input: CreateCheckoutInput,
        replay: tuple[CheckoutIntent, dict] | None,
        offer: CommerceOffer,
        customer: BillingCustomerRecord | None,
        attempt: int,
    ) -> PaymentProvider | None:
        try:
            return await self._providers.select(
                requested=replay[0].provider if replay else input.provider,
                current=customer.provider if customer else None,
                offer=offer,
            )
        except ProviderSelectionError:
            if not replay and attempt == 0 and self._find_checkout_winner(input):
                return None
            raise

    @staticmethod
    def _checkout_digest_matches(intent: CheckoutIntent, digest: str, replay: bool, attempt: int) -> bool:
        if intent.request_digest == digest:
            return True
        if not replay and attempt == 0:
            return False
        raise CheckoutConflictError("This operation key is already bound to a different checkout request")

    async def create_checkout(self, input: CreateCheckoutInput) -> CreateCheckoutResult:
        return await self._create_checkout_attempt(input, 0)

    async def _create_checkout_attempt(self, input: CreateCheckoutInput, attempt: int) -> CreateCheckoutResult:
        try:
            replay, offer_key, offer, quantity, snapshot = self._checkout_offer(input)
        except (UnknownOfferError, InvalidOfferQuantityError):
            if attempt == 0 and self._find_checkout_winner(input):
                return await self._create_checkout_attempt(input, 1)
            raise
        blocking = self.billing.get_blocking_subscription(input.account_id)
        customer = self.billing.get_customer_by_user_id(input.account_id)
        if not replay and isinstance(offer, SubscriptionOffer) and blocking is not None:
            if attempt == 0 and self._find_checkout_winner(input):
                return await self._create_checkout_attempt(input, 1)
            raise ActiveSubscriptionError("The account already has a blocking subscription")
        provider = await self._checkout_provider(input, replay, offer, customer, attempt)
        if provider is None:
            return await self._create_checkout_attempt(input, 1)
        reference = offer.providers.get(provider.provider)
        if reference is None:
            raise UnknownOfferError("Offer has no reference for the selected provider")

        provider_customer = self.billing.get_customer_by_user_id(
            input.account_id,
            provider.provider,
        )
        metadata = dict(input.metadata)
        metadata["bursar_account_id"] = input.account_id
        if isinstance(offer, SubscriptionOffer):
            metadata["plan_slug"] = offer.plan
            metadata["billing_interval"] = offer.billing_interval.unit
            checkout_kind = "subscription"
        else:
            with localcontext() as context:
                context.prec = 50
                metadata["credits"] = _js_decimal_string(offer.credits_per_unit * quantity)
            metadata["quantity"] = str(quantity)
            checkout_kind = "credit_topup"

        digest_value = {
            "accountId": input.account_id,
            "cancelUrl": input.cancel_url,
            "checkoutKind": "subscription" if checkout_kind == "subscription" else "topup",
            "email": input.email,
            "metadata": sorted(metadata.items(), key=lambda entry: entry[0].encode("utf-16-be", "surrogatepass")),
            "offerKey": offer_key,
            "provider": provider.provider,
            "quantity": quantity,
            "returnUrl": input.return_url,
        }
        if input.region is not None:
            digest_value["region"] = input.region
        request_digest = hashlib.sha256(_js_json_bytes(digest_value)).hexdigest()

        def create_intent() -> CheckoutIntent:
            return self.billing.create_or_get_checkout_intent(
                CheckoutIntentCreate(
                    subject_id=input.subject_id,
                    account_id=input.account_id,
                    provider=provider.provider,
                    operation_key=input.operation_key,
                    checkout_kind=checkout_kind,
                    product_key=offer_key,
                    request_digest=request_digest,
                    provider_customer_id=provider_customer.provider_customer_id if provider_customer else None,
                    region=input.region,
                    expected_revision_id=snapshot,
                    expires_at=(
                        datetime.now(UTC) + timedelta(milliseconds=self.options.checkout_intent_ttl_ms)
                    ).isoformat(),
                )
            )

        try:
            intent = replay[0] if replay else create_intent()
        except Exception as exc:
            if attempt == 0 and (
                (isinstance(exc, StoreError) and exc.details and exc.details.get("sql_state") == "40001")
                or self._find_checkout_winner(input)
            ):
                return await self._create_checkout_attempt(input, 1)
            raise
        if not self._checkout_digest_matches(intent, request_digest, replay is not None, attempt):
            return await self._create_checkout_attempt(input, 1)
        existing = await self._existing_checkout_result(intent, provider, offer_key)
        if existing is not None:
            return existing

        session = await provider.create_checkout_session(
            CheckoutParams(
                account_id=input.account_id,
                customer_id=intent.provider_customer_id,
                email=input.email,
                product_id=_external_id(reference, self.options.provider_environment),
                type=("subscription" if isinstance(offer, SubscriptionOffer) else "credit_pack"),
                quantity=quantity,
                trial=(
                    CheckoutTrial.model_validate(offer.trial.model_dump())
                    if isinstance(offer, SubscriptionOffer) and offer.trial
                    else None
                ),
                return_url=_replace_intent(input.return_url, intent.id),
                cancel_url=_replace_intent(input.cancel_url, intent.id),
                metadata={**metadata, "checkout_intent_id": intent.id},
                idempotency_key=f"bursar:checkout:{intent.id}",
            )
        )
        # Complete every fallible local write before publishing the session on
        # the intent. If either write fails, an exact replay reaches the
        # provider with the same idempotency key and repairs the open intent.
        customer_id = session.customer_id
        if (
            input.account_id
            and customer_id
            and (provider_customer is None or customer_id != provider_customer.provider_customer_id)
        ):
            self.billing.upsert_customer(
                provider.provider,
                customer_id,
                input.account_id,
                input.email,
            )
        self.billing.update_checkout_intent(
            intent.id,
            CheckoutIntentUpdate(
                provider_session_id=session.provider_session_id,
                checkout_url=session.url,
            ),
        )
        return CreateCheckoutResult(
            intent_id=intent.id,
            url=session.url,
            provider=provider.provider,
            offer_key=offer_key,
        )

    def get_checkout_status(
        self,
        intent_id: str,
        subject_id: str,
    ) -> CheckoutStatusResult:
        intent = self.billing.get_checkout_intent(intent_id, subject_id)
        if intent is None:
            raise CommerceResourceNotFoundError("Checkout intent not found")
        status = _status_value(intent.status)
        expired = status == "open" and datetime.fromisoformat(intent.expires_at) <= datetime.now(UTC)
        if expired:
            mapped: CommerceCheckoutStatus = "expired"
        elif status == "open":
            mapped = "pending"
        elif status == "completed":
            mapped = "succeeded"
        elif status == "failed":
            mapped = "failed"
        elif status == "expired":
            mapped = "expired"
        else:
            raise ValueError(f"Unsupported checkout intent status: {status}")
        return CheckoutStatusResult(
            intent_id=intent.id,
            status=mapped,
        )

    async def cancel_subscription(
        self,
        account_id: str,
        operation_key: str,
    ) -> SubscriptionCommandResult:
        operation_key = require_stable_key(operation_key, "operation_key")
        subscription = self.billing.get_user_subscription(account_id)
        if subscription is None or not subscription.provider_subscription_id:
            raise CommerceResourceNotFoundError("No active subscription found")
        if _status_value(subscription.status) not in {
            "active",
            "trialing",
            "past_due",
        }:
            return SubscriptionCommandResult(ok=True)
        provider = await self._providers.get(subscription.provider)
        if not isinstance(provider, SubscriptionCancellationProvider):
            raise ProviderCapabilityNotSupportedError(
                provider.provider,
                "cancel_subscription",
            )
        await provider.cancel_subscription(
            subscription.provider_subscription_id,
            scope_stable_key(
                operation_key, "cancel-subscription", subscription.provider, subscription.provider_subscription_id
            ),
        )
        self.billing.ingest_billing_event(
            BillingEvent(
                provider=subscription.provider,
                event_id=f"cancel_{account_id}_{operation_key}",
                event_type=BillingEventType.subscription_cancellation_scheduled,
                occurred_at=datetime.now(UTC).isoformat(),
                account_id=account_id,
                customer=BillingCustomerInfo(provider_customer_id=subscription.provider_customer_id),
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription.provider_subscription_id,
                    cancel_at_period_end=True,
                ),
            )
        )
        return SubscriptionCommandResult(ok=True, pending=True)

    async def reactivate_subscription(
        self,
        account_id: str,
        operation_key: str,
    ) -> SubscriptionCommandResult:
        operation_key = require_stable_key(operation_key, "operation_key")
        subscription = self.billing.get_user_subscription(account_id)
        if subscription is None or not subscription.provider_subscription_id:
            raise CommerceResourceNotFoundError("No subscription found")
        status = _status_value(subscription.status)
        if (status == "active" and not subscription.cancel_at_period_end) or (
            not subscription.cancel_at_period_end and status != "canceled"
        ):
            return SubscriptionCommandResult(ok=True)
        provider = await self._providers.get(subscription.provider)
        if not isinstance(provider, SubscriptionReactivationProvider):
            raise ProviderCapabilityNotSupportedError(
                provider.provider,
                "reactivate_subscription",
            )
        await provider.reactivate_subscription(
            subscription.provider_subscription_id,
            scope_stable_key(
                operation_key, "reactivate-subscription", subscription.provider, subscription.provider_subscription_id
            ),
        )
        self.billing.ingest_billing_event(
            BillingEvent(
                provider=subscription.provider,
                event_id=f"reactivate_{account_id}_{operation_key}",
                event_type=BillingEventType.subscription_cancellation_unscheduled,
                occurred_at=datetime.now(UTC).isoformat(),
                account_id=account_id,
                customer=BillingCustomerInfo(provider_customer_id=subscription.provider_customer_id),
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription.provider_subscription_id,
                    cancel_at_period_end=False,
                ),
            )
        )
        return SubscriptionCommandResult(ok=True, pending=True)

    async def cancel_all_subscriptions(
        self,
        account_id: str,
        operation_key: str,
    ) -> CancelAllSubscriptionsResult:
        operation_key = require_stable_key(operation_key, "operation_key")
        subscriptions = self.billing.list_cancellable_subscriptions(account_id)
        results: list[CancelSubscriptionResult] = []
        failures: list[Exception] = []
        for subscription in subscriptions:
            try:
                provider = await self._providers.get(subscription.provider)
                if not isinstance(provider, SubscriptionCancellationProvider):
                    raise ProviderCapabilityNotSupportedError(
                        provider.provider,
                        "cancel_subscription",
                    )
                key = scope_stable_key(
                    operation_key,
                    "cancel-all",
                    subscription.provider,
                    subscription.provider_subscription_id,
                    field="operation_key",
                )
                await provider.cancel_subscription(subscription.provider_subscription_id, key)
                self.billing.ingest_billing_event(
                    BillingEvent(
                        provider=subscription.provider,
                        event_id=f"cancel_all_{account_id}_{key}",
                        event_type=BillingEventType.subscription_cancellation_scheduled,
                        occurred_at=datetime.now(UTC).isoformat(),
                        account_id=account_id,
                        customer=BillingCustomerInfo(provider_customer_id=subscription.provider_customer_id),
                        subscription=BillingSubscriptionInfo(
                            provider_subscription_id=subscription.provider_subscription_id,
                            cancel_at_period_end=True,
                        ),
                    )
                )
                results.append(
                    CancelSubscriptionResult(
                        provider=subscription.provider,
                        provider_subscription_id=subscription.provider_subscription_id,
                        canceled=True,
                    )
                )
            except Exception as exc:
                failures.append(exc)
                results.append(
                    CancelSubscriptionResult(
                        provider=subscription.provider,
                        provider_subscription_id=subscription.provider_subscription_id,
                        canceled=False,
                        error=str(exc),
                    )
                )
        if failures:
            raise ExceptionGroup("One or more subscriptions could not be cancelled", failures)
        return CancelAllSubscriptionsResult(
            account_id=account_id,
            canceled_count=len(results),
            subscriptions=results,
        )

    def _account_subscription_summary(
        self,
        account_id: str,
        subscription: BillingSubscriptionState | None,
        entitlement: GetUserPlanResult,
        config: BursarConfig,
        pending: BillingSubscriptionChange | None,
    ) -> AccountSubscriptionSummary:
        pending_change = None
        if pending is not None:
            plan_key = pending.to_offer.plan
            interval = pending.to_offer.interval
            if (
                not plan_key
                or plan_key not in config.plans
                or interval not in {"month", "year"}
                or not pending.effective_at
            ):
                raise CoreBillingDataUnavailableError("Pending subscription change has incomplete catalog context")
            pending_change = NormalizedPendingPlanChange(
                plan_key=plan_key,
                interval=cast(Literal["month", "year"], interval),
                effective_at=pending.effective_at,
                scheduled=pending.effective == "renewal" and pending.error_message != "provider_outcome_unknown",
                provider_outcome_unknown=pending.error_message == "provider_outcome_unknown",
                provider_operation_id=pending.provider_operation_id,
            )
        status = subscription.status if subscription else None
        is_current = status in _CURRENT_SUBSCRIPTION_STATUSES
        is_entitled = entitlement.plan_key is not None
        plan_key = entitlement.plan_key or (subscription.plan if is_current and subscription else None)
        if plan_key and plan_key not in config.plans:
            raise CoreBillingDataUnavailableError("The account plan is not present in the catalog")
        grace_ends_at = subscription.grace_ends_at if subscription else None
        in_grace = (
            status == "past_due"
            and grace_ends_at is not None
            and datetime.fromisoformat(grace_ends_at) > datetime.now(UTC)
        )
        access_state = (
            "grace" if is_entitled and in_grace else "entitled" if is_entitled else "blocked" if status else "none"
        )
        return AccountSubscriptionSummary(
            account_id=account_id,
            plan_key=plan_key,
            status=status,
            lifecycle_state=status or "none",
            access_state=access_state,
            is_current=is_current,
            is_entitled=is_entitled,
            is_blocking_checkout=status in _BLOCKING_SUBSCRIPTION_STATUSES,
            is_cancellable=(
                status in {"active", "trialing", "past_due"}
                and not bool(subscription and subscription.cancel_at_period_end)
            ),
            is_terminal=status in _TERMINAL_SUBSCRIPTION_STATUSES,
            subscription=subscription,
            pending_change=pending_change,
        )

    def get_account_subscription_summary(self, account_id: str) -> AccountSubscriptionSummary:
        subscription = self.billing.get_user_subscription(account_id)
        entitlement = self.credits.get_user_plan(account_id)
        config = self._active_config()
        pending = (
            self.billing.get_open_billing_subscription_change(
                subscription.provider,
                subscription.provider_subscription_id,
            )
            if subscription
            else None
        )
        return self._account_subscription_summary(
            account_id,
            subscription,
            entitlement,
            config,
            pending,
        )

    async def _plan_context(
        self,
        account_id: str,
        offer_key: str,
        region: str | None = None,
    ) -> dict[str, Any]:
        subscription = self.billing.get_active_subscription(account_id)
        entitlement = self.credits.get_user_plan(account_id)
        config, _key, offer = self._resolve_offer(
            offer_key=offer_key,
            checkout_type="subscription",
        )
        if subscription is None or not subscription.provider_subscription_id:
            raise CommerceResourceNotFoundError("No active subscription found")
        if not isinstance(offer, SubscriptionOffer):
            raise UnknownOfferError()
        if region is not None:
            import re

            region = region.strip().upper()
            if not re.fullmatch(r"[A-Z]{2}(-[A-Z0-9]{1,3})?", region):
                raise UnknownOfferError("Invalid trusted region")
        if not offer_is_available(offer.availability, region):
            raise UnknownOfferError("Target offer is outside its availability")
        provider = await self._providers.select(
            requested=subscription.provider,
            current=subscription.provider,
            offer=offer,
        )
        reference = offer.providers.get(provider.provider)
        if reference is None:
            raise UnknownOfferError("Target offer is unavailable from the provider")
        if isinstance(reference, StripePriceReference):
            persisted = self.billing.resolve_offer(
                provider.provider,
                None,
                resolve_provider_id(reference.price_id, self.options.provider_environment),
            )
        elif isinstance(reference, DodoProductReference):
            persisted = self.billing.resolve_offer(
                provider.provider,
                resolve_provider_id(reference.product_id, self.options.provider_environment),
                None,
            )
        else:
            persisted = self.billing.resolve_offer_by_lookup(
                provider.provider,
                resolve_provider_id(reference.external_id, self.options.provider_environment),
            )
        if persisted is None:
            raise CommerceResourceNotFoundError("Target offer is not present in persisted billing state")
        if persisted.offer_key != offer_key:
            raise CoreBillingDataUnavailableError("Target provider reference resolves to a different offer")
        if not subscription.offer_key:
            raise CoreBillingDataUnavailableError("Current subscription offer is unknown")
        current_plan = entitlement.plan_key or subscription.plan
        if not current_plan:
            raise CommerceResourceNotFoundError("Current subscription plan is unknown")
        classified = classify_subscription_change(
            config,
            current_plan,
            subscription.interval,
            offer,
            subscription.interval_count,
            subscription.offer_key == persisted.offer_key,
        )
        return {
            "subscription": subscription,
            "provider": provider,
            "persisted": persisted,
            "offer": offer,
            "product_id": _external_id(reference, self.options.provider_environment),
            "classification": classified.classification,
            "policy": classified.policy,
            "target_interval": classified.target_interval,
        }

    async def _refresh_plan_preview(
        self,
        context: dict[str, Any],
    ) -> ChangePlanPreview:
        provider = cast(PaymentProvider, context["provider"])
        if not isinstance(provider, PlanChangePreviewProvider):
            raise ProviderCapabilityNotSupportedError(
                provider.provider,
                "preview_change_plan",
            )
        effective_at, proration = _plan_change_provider_args(context["policy"])
        raw_preview = await provider.preview_change_plan(
            PreviewChangePlanParams.model_validate(
                {
                    "provider_subscription_id": context["subscription"].provider_subscription_id,
                    "product_id": context["product_id"],
                    "effective_at": effective_at,
                    "proration_billing_mode": proration,
                }
            )
        )
        try:
            preview = ChangePlanPreview.model_validate(raw_preview)
        except ValidationError as error:
            raise ProviderResponseError(
                provider.provider,
                "preview_change_plan",
                cause=error,
            ) from error
        if context["policy"].effective == "renewal" and preview.next_billing_date is None:
            raise ProviderResponseError(
                provider.provider,
                "preview_change_plan",
                details={"field": "next_billing_date"},
            )
        return preview

    async def preview_plan_change(
        self,
        account_id: str,
        *,
        offer_key: str,
        region: str | None = None,
    ) -> PlanChangePreviewResult:
        context = await self._plan_context(account_id, offer_key, region)
        offer = cast(SubscriptionOffer, context["offer"])
        if context["classification"] == "unchanged":
            return PlanChangePreviewResult(
                unchanged=True,
                classification="unchanged",
                scheduled=False,
                plan_id=offer.plan,
                interval=context["target_interval"],
            )
        preview = await self._refresh_plan_preview(context)
        return PlanChangePreviewResult(
            unchanged=False,
            classification=context["classification"],
            scheduled=context["policy"].effective == "renewal",
            plan_id=offer.plan,
            interval=context["target_interval"],
            preview=preview,
            quote_fingerprint=_quote_fingerprint(preview),
        )

    def _replay_plan_change(
        self, change: BillingSubscriptionChange, offer_key: str, quote_fingerprint: str, region: str | None
    ) -> ConfirmPlanChangeResult:
        if (
            change.to_offer.offer_key != offer_key
            or change.region != (region.strip().upper() if region is not None else None)
            or change.quote_fingerprint != quote_fingerprint
        ):
            raise CheckoutConflictError("Plan change operation key was reused with different parameters")
        if change.state in ("failed", "canceled"):
            raise CheckoutConflictError("Plan change operation is terminal; use a new operation key")
        applied = change.state == "applied"
        unknown = not applied and change.error_message == "provider_outcome_unknown"
        return ConfirmPlanChangeResult(
            success=True,
            pending=not applied,
            unchanged=applied,
            scheduled=not applied and change.effective == "renewal" and not unknown,
            provider_outcome_unknown=unknown,
            effective_at=change.effective_at,
            plan_id=change.to_offer.plan,
            interval=change.to_offer.interval.value,
        )

    async def confirm_plan_change(  # noqa: C901
        self,
        account_id: str,
        operation_key: str,
        *,
        offer_key: str,
        quote_fingerprint: str,
        region: str | None = None,
    ) -> ConfirmPlanChangeResult:
        operation_key = require_stable_key(operation_key, "operation_key")
        subscription = self.billing.get_active_subscription(account_id)
        if subscription is not None:
            prior = self.billing.find_billing_subscription_change(
                subscription.provider, subscription.provider_subscription_id, operation_key
            )
            if prior is not None:
                return self._replay_plan_change(prior, offer_key, quote_fingerprint, region)
        context = await self._plan_context(account_id, offer_key, region)
        offer = cast(SubscriptionOffer, context["offer"])
        if context["classification"] == "unchanged":
            return ConfirmPlanChangeResult(
                success=True,
                unchanged=True,
                plan_id=offer.plan,
                interval=context["target_interval"],
            )
        subscription = cast(BillingSubscriptionState, context["subscription"])
        existing = self.billing.get_open_billing_subscription_change(
            subscription.provider, subscription.provider_subscription_id
        )
        if existing is not None:
            if existing.idempotency_key == operation_key:
                return self._replay_plan_change(existing, offer_key, quote_fingerprint, region)
            raise CheckoutConflictError("A plan change is already awaiting reconciliation")
        preview = await self._refresh_plan_preview(context)
        refreshed = PlanChangePreviewResult(
            unchanged=False,
            classification=context["classification"],
            scheduled=context["policy"].effective == "renewal",
            plan_id=offer.plan,
            interval=context["target_interval"],
            preview=preview,
            quote_fingerprint=_quote_fingerprint(preview),
        )
        if quote_fingerprint != refreshed.quote_fingerprint:
            raise QuoteChangedError(refreshed)
        provider = cast(PaymentProvider, context["provider"])
        if not isinstance(provider, PlanChangeProvider):
            raise ProviderCapabilityNotSupportedError(
                provider.provider,
                "change_plan",
            )
        subscription = cast(BillingSubscriptionState, context["subscription"])
        cancellation_provider: SubscriptionCancellationProvider | None = None
        reactivation_provider: SubscriptionReactivationProvider | None = None
        if subscription.cancel_at_period_end:
            if not isinstance(provider, SubscriptionReactivationProvider):
                raise ProviderCapabilityNotSupportedError(
                    provider.provider,
                    "reactivate_subscription",
                )
            if not isinstance(provider, SubscriptionCancellationProvider):
                raise ProviderCapabilityNotSupportedError(
                    provider.provider,
                    "cancel_subscription",
                )
            reactivation_provider = provider
            cancellation_provider = provider
        scheduled = context["policy"].effective == "renewal"
        effective_at = preview.next_billing_date if scheduled else preview.effective_at or datetime.now(UTC).isoformat()
        if not effective_at:
            raise CoreBillingDataUnavailableError("The provider did not return the scheduled change date")
        change = self.billing.create_billing_subscription_change(
            BillingSubscriptionChangeInput(
                provider=subscription.provider,
                provider_subscription_id=subscription.provider_subscription_id,
                to_offer_id=context["persisted"].offer_id,
                region=region,
                quote_fingerprint=quote_fingerprint,
                effective_at=effective_at,
                effective=context["policy"].effective,
                idempotency_key=operation_key,
                proration_behavior=("none" if context["policy"].proration == "none" else "invoice_immediately"),
            )
        )
        if change.created is False:
            return self._replay_plan_change(change, offer_key, quote_fingerprint, region)
        if change.created is not True:
            raise StoreError("Plan change creation did not establish ownership", indeterminate=True)
        provider_key = scope_stable_key(
            change.id, "plan-change", subscription.provider, subscription.provider_subscription_id
        )
        cancellation_was_reactivated = False
        provider_mutation_started = False
        try:
            if subscription.cancel_at_period_end:
                reactivation = _require_capability(
                    reactivation_provider,
                    "Subscription reactivation capability disappeared during plan change",
                )
                provider_mutation_started = True
                await reactivation.reactivate_subscription(
                    subscription.provider_subscription_id,
                    scope_stable_key(provider_key, "keep"),
                )
                cancellation_was_reactivated = True
            provider_effective, proration = _plan_change_provider_args(context["policy"])
            provider_mutation_started = True
            result = await provider.change_plan(
                ChangePlanParams.model_validate(
                    {
                        "provider_subscription_id": subscription.provider_subscription_id,
                        "product_id": context["product_id"],
                        "effective_at": provider_effective,
                        "proration_billing_mode": proration,
                        "on_payment_failure": context["policy"].payment_failure,
                        "metadata": {
                            "bursar_account_id": account_id,
                            "plan_slug": offer.plan,
                            "billing_interval": context["target_interval"],
                        },
                        "idempotency_key": provider_key,
                    }
                )
            )
            operation_id = result.provider_operation_id if result is not None else None
        except Exception as exc:
            settled = self.billing.find_billing_subscription_change(
                subscription.provider, subscription.provider_subscription_id, operation_key
            )
            if settled is not None and settled.state == "applied":
                return self._replay_plan_change(settled, offer_key, quote_fingerprint, region)
            if isinstance(exc, ProviderOperationOutcomeUnknownError):
                with suppress(Exception):
                    self.billing.update_billing_subscription_change(
                        change.id,
                        BillingSubscriptionChangeUpdate(
                            state="scheduled" if scheduled else "awaiting_payment",
                            provider_operation_id=exc.provider_operation_id,
                            error_message="provider_outcome_unknown",
                        ),
                    )
                raise
            if provider_mutation_started and not is_definitive_provider_rejection(exc):
                with suppress(Exception):
                    self.billing.update_billing_subscription_change(
                        change.id,
                        BillingSubscriptionChangeUpdate(
                            state="scheduled" if scheduled else "awaiting_payment",
                            error_message="provider_outcome_unknown",
                        ),
                    )
                raise
            failure: Exception = exc
            if cancellation_was_reactivated:
                try:
                    cancellation = _require_capability(
                        cancellation_provider,
                        "Subscription cancellation capability disappeared during plan change compensation",
                    )
                    await cancellation.cancel_subscription(
                        subscription.provider_subscription_id,
                        scope_stable_key(provider_key, "restore-cancellation"),
                    )
                except Exception as compensation_error:
                    self.billing.update_billing_subscription_change(
                        change.id,
                        BillingSubscriptionChangeUpdate(
                            state="scheduled" if scheduled else "awaiting_payment",
                            error_message="provider_outcome_unknown",
                        ),
                    )
                    raise ExceptionGroup(
                        "Plan change failed and the original subscription cancellation could not be restored",
                        [exc, compensation_error],
                    ) from exc
            self.billing.update_billing_subscription_change(
                change.id,
                BillingSubscriptionChangeUpdate(
                    state="failed",
                    error_message=persisted_diagnostic_summary(failure, "subscription_change_failed"),
                ),
            )
            raise
        try:
            self.billing.update_billing_subscription_change(
                change.id,
                BillingSubscriptionChangeUpdate(
                    state="scheduled" if scheduled else "awaiting_payment", provider_operation_id=operation_id
                ),
            )
        except Exception:
            settled = self.billing.find_billing_subscription_change(
                subscription.provider, subscription.provider_subscription_id, operation_key
            )
            if settled is not None and settled.state == "applied":
                return self._replay_plan_change(settled, offer_key, quote_fingerprint, region)
            raise
        return ConfirmPlanChangeResult(
            success=True,
            pending=True,
            scheduled=scheduled,
            effective_at=effective_at,
            plan_id=offer.plan,
            interval=context["target_interval"],
        )

    async def cancel_scheduled_plan_change(
        self,
        account_id: str,
        operation_key: str,
    ) -> dict[str, bool]:
        operation_key = require_stable_key(operation_key, "operation_key")
        subscription = self.billing.get_active_subscription(account_id)
        if subscription is None:
            raise CommerceResourceNotFoundError("No active subscription found")
        change = self.billing.get_open_billing_subscription_change(
            subscription.provider,
            subscription.provider_subscription_id,
        )
        if change is None or change.state != "scheduled" or change.effective != "renewal":
            raise CommerceResourceNotFoundError("No scheduled plan change found")
        provider = await self._providers.get(subscription.provider)
        if not isinstance(provider, ScheduledPlanChangeCancellationProvider):
            raise ProviderCapabilityNotSupportedError(
                provider.provider,
                "cancel_scheduled_plan_change",
            )
        await provider.cancel_scheduled_plan_change(
            subscription.provider_subscription_id,
            change.provider_operation_id,
            idempotency_key=scope_stable_key(operation_key, "cancel-plan-change", subscription.provider, change.id),
        )
        self.billing.update_billing_subscription_change(
            change.id,
            BillingSubscriptionChangeUpdate(state="canceled"),
        )
        return {"success": True}

    async def create_portal_session(
        self,
        account_id: str,
        return_url: str,
        *,
        purpose: Literal["billing", "payment-method"] = "billing",
        cancel_url: str | None = None,
    ) -> ProviderUrlResult:
        subscription = self.billing.get_user_subscription(account_id)
        customer = self.billing.get_customer_by_user_id(
            account_id,
            subscription.provider if subscription else None,
        )
        if customer is None or not customer.provider_customer_id:
            raise CommerceResourceNotFoundError("No billing customer found")
        provider = await self._providers.get(customer.provider)
        if purpose == "payment-method":
            if subscription is not None and subscription.provider_subscription_id:
                if not isinstance(provider, UpdatePaymentMethodProvider):
                    raise ProviderCapabilityNotSupportedError(
                        provider.provider,
                        "create_update_payment_method_session",
                    )
                return await provider.create_update_payment_method_session(
                    UpdatePaymentMethodParams(
                        customer_id=customer.provider_customer_id,
                        subscription_id=subscription.provider_subscription_id,
                        return_url=return_url,
                    )
                )
            if not isinstance(provider, PaymentMethodSetupProvider):
                raise ProviderCapabilityNotSupportedError(
                    provider.provider,
                    "create_payment_method_setup_session",
                )
            return await provider.create_payment_method_setup_session(
                PaymentMethodSetupParams(
                    customer_id=customer.provider_customer_id,
                    return_url=return_url,
                    cancel_url=cancel_url,
                )
            )
        if not isinstance(provider, CustomerPortalProvider):
            raise ProviderCapabilityNotSupportedError(
                provider.provider,
                "create_customer_portal_session",
            )
        return await provider.create_customer_portal_session(
            PortalParams(
                customer_id=customer.provider_customer_id,
                return_url=return_url,
            )
        )

    def _preferences(
        self,
        account_id: str,
        current: BillingPreferences | None,
    ) -> BillingPreferences:
        values = {
            **_DEFAULT_PREFERENCES,
            **self.options.preference_defaults.model_dump(exclude_none=True),
        }
        if current is not None:
            values.update(current.model_dump(exclude={"user_id"}))
        return BillingPreferences(user_id=account_id, **values)

    def update_preferences(
        self,
        account_id: str,
        patch: dict[str, bool],
    ) -> BillingPreferences:
        current = self.billing.get_user_preferences(account_id)
        next_preferences = self._preferences(account_id, current)
        next_preferences = next_preferences.model_copy(update=patch)
        self.billing.update_user_preferences(next_preferences)
        return next_preferences

    @staticmethod
    def _ledger_document(entry: Any) -> BillingDocumentLedgerRef | None:
        metadata = entry.metadata or {}
        provider = metadata.get("provider") if isinstance(metadata.get("provider"), str) else None
        document_id = next(
            (
                metadata.get(key)
                for key in (
                    "provider_document_id",
                    "provider_invoice_id",
                    "provider_payment_id",
                )
                if isinstance(metadata.get(key), str)
            ),
            None,
        )
        if not document_id:
            return None
        return BillingDocumentLedgerRef(
            kind="ledger_entry",
            ledger_entry_id=entry.entry_id,
            provider=provider,
            provider_document_id=document_id,
            created_at=entry.created_at,
            entry_type=entry.entry_type,
            amount=entry.amount,
        )

    async def get_account_overview(
        self,
        account_id: str,
    ) -> AccountCommerceOverview:
        try:
            balance = self.credits.get_balance(account_id)
            available = self.credits.get_available(account_id)
            buckets = self.credits.get_bucket_balances(account_id)
            entitlement = self.credits.get_user_plan(account_id)
            allowance = self.credits.check_allowance(account_id)
            subscription = self.billing.get_user_subscription(account_id)
            preferences = self._preferences(
                account_id,
                self.billing.get_user_preferences(account_id),
            )
        except Exception as exc:
            raise CoreBillingDataUnavailableError("Core credit state is unavailable") from exc

        pending_change = (
            self.billing.get_open_billing_subscription_change(
                subscription.provider,
                subscription.provider_subscription_id,
            )
            if subscription
            else None
        )
        config = self._active_config()
        subscription_summary = self._account_subscription_summary(
            account_id,
            subscription,
            entitlement,
            config,
            pending_change,
        )
        transactions_available = usage_available = documents_available = True
        try:
            transactions = [
                entry
                for entry in self.credits.list_ledger_entries(
                    account_id,
                    limit=50,
                ).items
                if entry.entry_type != "usage"
            ]
        except Exception:
            transactions_available = False
            transactions = []
        try:
            usage = self.credits.list_usage_charges(
                account_id,
                limit=100,
                include_record_only=False,
            ).items
        except Exception:
            usage_available = False
            usage = []
        try:
            invoices = self.billing.list_billing_invoices(account_id).items
        except Exception:
            documents_available = False
            invoices = []

        documents: list[BillingDocumentRef] = [
            BillingDocumentInvoiceRef(
                kind="provider_invoice",
                provider=invoice.provider,
                provider_document_id=invoice.provider_invoice_id,
                status=invoice.status,
                amount_paid_minor=invoice.amount_paid_minor,
                amount_due_minor=invoice.amount_due_minor,
                currency=invoice.currency,
                period_start=invoice.period_start,
                period_end=invoice.period_end,
            )
            for invoice in invoices
        ]
        documents.extend(document for entry in transactions if (document := self._ledger_document(entry)) is not None)

        payment_methods: list[Any] = []
        payment_methods_available = True
        auto_recharge = None
        auto_recharge_available = True
        try:
            customer = self.billing.get_customer_by_user_id(
                account_id,
                subscription.provider if subscription else None,
            )
            if customer is not None:
                provider = await self._providers.get(customer.provider)
                if isinstance(provider, PaymentMethodsProvider):
                    payment_methods = await provider.list_payment_methods(customer.provider_customer_id)
                else:
                    payment_methods_available = False
                try:
                    auto_recharge = await self.billing.auto_recharge.get_status(
                        account_id,
                        provider,
                    )
                except Exception as exc:
                    auto_recharge_available = False
                    self.logger.warn(
                        "[CommerceService] auto-recharge overview unavailable",
                        {"account_id": account_id, "error": str(exc)},
                    )
        except Exception as exc:
            payment_methods_available = False
            auto_recharge_available = False
            self.logger.warn(
                "[CommerceService] provider overview unavailable",
                {"account_id": account_id, "error": str(exc)},
            )

        credit_policy = entitlement.credit_policy
        floor = (
            -(credit_policy.credit_limit or Decimal(0))
            if credit_policy is not None and credit_policy.type == "credit_line"
            else Decimal(0)
        )
        allowance_remaining = allowance.allowance_remaining if allowance is not None else Decimal(0)
        spend_order = [
            *(
                [
                    CreditSpendSource(
                        type="allowance",
                        key="allowance",
                        label="Plan allowance",
                        priority=entitlement.allowance.priority,
                    )
                ]
                if entitlement.allowance is not None
                else []
            ),
            *[
                CreditSpendSource(
                    type="bucket",
                    key=bucket.bucket_key,
                    label=bucket.label,
                    priority=bucket.priority,
                )
                for bucket in buckets.buckets
            ],
        ]
        spend_order.sort(key=lambda source: (source.priority, 0 if source.type == "allowance" else 1, source.key))
        return AccountCommerceOverview(
            account_id=account_id,
            credits=AccountCreditOverview(
                ledger_balance=balance.balance,
                effective_spendable_balance=(available.available + allowance_remaining - floor),
                lifetime_purchases=balance.lifetime_purchased,
                allowance=AccountAllowanceOverview(
                    remaining=allowance_remaining,
                    limit=entitlement.allowance.amount if entitlement.allowance is not None else None,
                    period_start=allowance.period_start if allowance is not None else None,
                    period_end=allowance.period_end if allowance is not None else None,
                ),
                buckets=buckets.buckets,
                buckets_by_key={bucket.bucket_key: bucket.balance for bucket in buckets.buckets},
                spend_order=spend_order,
                display=(
                    AccountCreditDisplay(
                        currency=config.credits.display.currency,
                        units_per_major=config.credits.display.units_per_major,
                    )
                    if config.credits.display
                    else None
                ),
            ),
            entitlement=entitlement,
            subscription_summary=subscription_summary,
            subscription=subscription,
            pending_change=pending_change,
            preferences=preferences,
            payment_methods=payment_methods,
            documents=documents,
            provider_invoices=invoices,
            transactions=transactions,
            usage=usage,
            auto_recharge=auto_recharge,
            availability=CommerceSectionAvailability(
                payment_methods=payment_methods_available,
                documents=documents_available and transactions_available,
                provider_invoices=documents_available,
                transactions=transactions_available,
                usage=usage_available,
                auto_recharge=auto_recharge_available,
            ),
        )

    async def get_invoice_link(
        self,
        account_id: str,
        document: BillingDocumentRef,
    ) -> ProviderUrlResult:
        provider_name: str
        provider_document_id: str
        invoice_id: str | None = None
        payment: BillingPaymentRecord | None = None
        ledger_metadata: dict[str, Any] = {}
        if document.kind == "provider_invoice":
            if not self.billing.has_billing_invoice(account_id, document.provider, document.provider_document_id):
                raise CommerceResourceNotFoundError("Invoice not found")
            provider_name = document.provider
            provider_document_id = document.provider_document_id
            invoice_id = provider_document_id
        else:
            entry = self.credits.get_ledger_entry(
                account_id,
                document.ledger_entry_id,
            )
            if entry is None:
                raise CommerceResourceNotFoundError("Ledger entry not found")
            owned = self._ledger_document(entry)
            if owned is None or owned.provider is None or owned.provider_document_id is None:
                raise CommerceResourceNotFoundError("No provider document is associated with the ledger entry")
            provider_name = owned.provider
            provider_document_id = owned.provider_document_id
            ledger_metadata = entry.metadata or {}
            if self.billing.has_billing_invoice(account_id, provider_name, provider_document_id):
                invoice_id = provider_document_id
        payment_id = ledger_metadata.get("provider_payment_id") or provider_document_id
        if (
            document.kind == "ledger_entry" and (invoice_id is None or ledger_metadata.get("provider_payment_id"))
        ) or provider_name == "dodo":
            if isinstance(payment_id, str):
                candidate = self.billing.get_billing_payment(provider_name, payment_id)
                if (
                    candidate is not None
                    and candidate.user_id == account_id
                    and candidate.provider == provider_name
                    and candidate.provider_payment_id == payment_id
                    and provider_document_id in {candidate.provider_payment_id, candidate.provider_invoice_id}
                    and (provider_name != "dodo" or invoice_id is None or candidate.provider_invoice_id == invoice_id)
                ):
                    payment = candidate
            if payment is None and (invoice_id is None or provider_name == "dodo"):
                raise CommerceResourceNotFoundError("Invoice not found")
        if invoice_id is None and payment is not None:
            invoice_id = payment.provider_invoice_id
        provider = await self._providers.get(provider_name)
        if not isinstance(provider, InvoiceUrlProvider):
            raise ProviderCapabilityNotSupportedError(
                provider.provider,
                "get_invoice_url",
            )
        result = await provider.get_invoice_url(
            InvoiceDocumentReference(
                provider_invoice_id=invoice_id,
                provider_payment_id=payment.provider_payment_id if payment else None,
            )
        )
        if result is None:
            raise CommerceResourceNotFoundError("No invoice URL is available")
        return result

    async def handle_webhook(
        self,
        *,
        raw_body: str,
        headers: dict[str, str],
        provider: str | None = None,
    ) -> CommerceWebhookResult:
        selected = await self._providers.select(requested=provider)
        return await selected.handle_webhook(WebhookRequest(raw_body=raw_body, headers=headers))

"""Wire the tenant-bound services exposed by Bursar."""

from __future__ import annotations

from bursar.accounts import AccountService
from bursar.billing.billing_service import BillingService as BillingCapability
from bursar.billing.billing_store import BillingStore
from bursar.billing.service_types import BillingServiceOptions
from bursar.billing.types import BillingEvent, BillingEventResult
from bursar.commerce.errors import CommerceNotConfiguredError
from bursar.commerce.service import CommerceService
from bursar.commerce.types import AutoRechargeInput, CommerceOptions
from bursar.credits.catalog import CatalogService
from bursar.credits.entitlement_service import EntitlementService
from bursar.credits.events import CreditEventEmitter
from bursar.credits.service import CreditsService as CreditsCapability
from bursar.credits.service_types import CreditsServiceOptions, PostDeductionContext
from bursar.credits.store import CreditStore
from bursar.errors import CapabilityNotConfiguredError, ConfigError
from bursar.shared.scope import validate_scopes


class Bursar:
    """Single application-facing boundary for credit and billing operations.

    The facade owns the lifecycle of both services and prevents application
    code from wiring unrelated credit and billing implementations together.
    Integrations should depend on ``bursar.credits`` and ``bursar.billing``
    rather than constructing lifecycle services independently.
    """

    credits: CreditsCapability
    catalog: CatalogService
    accounts: AccountService
    billing: BillingCapability | None
    commerce: CommerceService | None

    def __init__(
        self,
        *,
        credit_store: CreditStore,
        billing_store: BillingStore | None = None,
        credits_options: CreditsServiceOptions | None = None,
        billing_options: BillingServiceOptions | None = None,
        commerce_options: CommerceOptions | None = None,
        emitter: CreditEventEmitter | None = None,
    ) -> None:
        if credit_store is None:
            raise ConfigError("Bursar requires a credit_store")
        if billing_store is None and billing_options is not None:
            raise ConfigError("billing_options requires billing_store")
        if billing_store is None and commerce_options is not None:
            raise ConfigError("commerce_options requires billing_store")
        tenant_id = validate_scopes(
            credit_store,
            billing_store,
            commerce_options,
            credits_options.analytics if credits_options is not None else None,
            credits_options.usage_store if credits_options is not None else None,
        )
        if commerce_options is not None and tenant_id is not None:
            commerce_options = commerce_options.model_copy(update={"tenant_id": tenant_id})
        credits = CreditsCapability(
            store=credit_store,
            emitter=emitter,
            options=credits_options,
        )
        self.credits = credits
        self.entitlements = EntitlementService(credits)
        self.catalog = credits.catalog
        if commerce_options is not None:
            self.catalog._configure_storefront(commerce_options.provider_environment, set(commerce_options.providers))
        self.accounts = AccountService(credit_store)
        self.billing = (
            BillingCapability(
                billing_store,
                billing_options,
                provisioning=credits,
            )
            if billing_store is not None
            else None
        )
        self.commerce = (
            CommerceService(
                self.billing,
                credits,
                commerce_options,
            )
            if self.billing is not None and commerce_options is not None
            else None
        )
        commerce = self.commerce
        if commerce is not None:

            async def process_auto_recharge(context: PostDeductionContext) -> None:
                await commerce.auto_recharge.process_if_needed(AutoRechargeInput(account_id=context.user_id))

            credits._add_post_deduction_hook(process_auto_recharge)

    def require_billing(self) -> BillingCapability:
        """Return billing or raise the SDK's typed configuration error."""
        if self.billing is None:
            raise CapabilityNotConfiguredError("billing")
        return self.billing

    def require_commerce(self) -> CommerceService:
        """Return commerce or raise the SDK's typed configuration error."""
        if self.commerce is None:
            raise CommerceNotConfiguredError("Bursar commerce capability is not configured")
        return self.commerce

    def ingest_billing_event(self, event: BillingEvent) -> BillingEventResult:
        """Submit a normalized provider event through the facade."""
        return self.require_billing().ingest_billing_event(event)

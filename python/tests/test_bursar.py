from importlib.metadata import version
from types import SimpleNamespace
from typing import Any, cast, get_type_hints
from unittest.mock import Mock

import pytest

from bursar import (
    CapabilityNotConfiguredError,
    CatalogNotLoadedError,
    CommerceNotConfiguredError,
    ConfigError,
    CreditsCapability,
)
from bursar.billing.billing_service import BillingServiceOptions
from bursar.billing.billing_store import BillingStore
from bursar.billing.types import BillingEvent
from bursar.bursar import AccountService, Bursar, CatalogService
from bursar.commerce.types import CommerceOptions
from bursar.credits.service import CreditsService
from bursar.credits.store import CreditStore


def test_package_version_comes_from_installed_distribution_metadata() -> None:
    import bursar
    from bursar.credits import CreditsService as FocusedCreditsService

    assert bursar.__version__ == version("bursar")
    assert len(bursar.__all__) == len(set(bursar.__all__))
    assert not hasattr(bursar, "CommerceProviderRegistry")
    assert not hasattr(bursar, "CreditsService")
    assert FocusedCreditsService is CreditsService


def test_bursar_credits_exposes_only_the_curated_capability() -> None:
    expected_operations = {
        "add_credits",
        "aggregate_stats",
        "begin_billed_operation",
        "can_afford",
        "cancel_missing_charge",
        "check_allowance",
        "check_feature",
        "daily_spend",
        "deduct",
        "deduct_credits",
        "deduct_flat_job",
        "deduct_team",
        "execute_grant_program",
        "get_available",
        "get_balance",
        "get_bucket_balances",
        "get_ledger_entry",
        "get_operation_receipt",
        "get_quota_state",
        "get_user_plan",
        "grant_subscription_cycle",
        "list_ledger_entries",
        "list_quota_events",
        "list_usage_charges",
        "list_usage_charges_by_reference",
        "list_usage_entries",
        "migrate_plan_batch",
        "record_usage",
        "recover_fixed_job",
        "refund_credits",
        "refund_fixed_job",
        "reverse_usage_charge",
        "release",
        "renew",
        "reserve",
        "revoke_credits_by_entry_type",
        "run_billed",
        "run_billed_async",
        "resume_billed_operation",
        "set_user_plan",
        "settle",
        "spend_by_model",
        "spend_by_user",
        "start_plan_migration",
        "sweep_expired_credits",
        "top_users",
        "unset_user_plan",
    }

    assert get_type_hints(Bursar)["credits"] is CreditsCapability
    assert {
        name for name, value in CreditsCapability.__dict__.items() if callable(value) and not name.startswith("_")
    } == (expected_operations)
    credits = Bursar(credit_store=Mock(spec=CreditStore)).credits
    for name in ("cancel_missing_charge", "recover_fixed_job", "refund_fixed_job"):
        assert callable(getattr(credits, name))


def test_catalog_owns_history_and_shares_the_credits_cache():
    revision = Mock(version=1, config={"version": 1})
    store = Mock(spec=CreditStore)
    store.get_active_catalog.return_value = revision
    store.get_catalog_revision.return_value = revision
    store.get_catalog_history.return_value = [revision]
    store.apply_due_plan_changes.return_value = 7
    sdk = Bursar(credit_store=store)

    assert sdk.catalog is sdk.credits.catalog
    assert sdk.catalog.get_active() is revision
    assert sdk.catalog.get_revision(1) is revision
    assert sdk.catalog.get_history() == [revision]
    assert sdk.catalog.apply_due_changes(7) == 7
    store.apply_due_plan_changes.assert_called_once_with(7)
    store.get_catalog_revision.assert_called_once_with(1)


def test_bursar_always_owns_billing_provisioning():
    sdk = Bursar(
        credit_store=cast(CreditStore, object()),
        billing_store=cast(BillingStore, object()),
        billing_options=BillingServiceOptions(auto_select_entitlement_source=False),
    )
    billing = sdk.require_billing()
    assert billing._provisioning is sdk.credits
    assert billing._auto_select_entitlement_source is False


def test_bursar_rejects_missing_store_and_invalid_tenant():
    with pytest.raises(ConfigError, match="credit_store"):
        Bursar(credit_store=cast(Any, None))
    with pytest.raises(ConfigError, match="UUID"):
        Bursar(credit_store=cast(CreditStore, SimpleNamespace(tenant_id="invalid")))


@pytest.mark.parametrize(
    "options",
    [
        {"billing_options": BillingServiceOptions()},
        {"commerce_options": cast(Any, object())},
    ],
)
def test_bursar_rejects_options_for_unconfigured_capabilities(options: dict[str, Any]) -> None:
    with pytest.raises(ConfigError, match="requires billing_store"):
        Bursar(credit_store=cast(CreditStore, object()), **options)


def test_bursar_rejects_provider_environment_drift() -> None:
    class TestCreditStore:
        provider_environment = "live"

    class TestBillingStore:
        provider_environment = "test"

    async def provider_factory(_context):
        raise AssertionError("provider must not be loaded for invalid configuration")

    with pytest.raises(ConfigError, match="provider environments must match"):
        Bursar(
            credit_store=cast(CreditStore, TestCreditStore()),
            billing_store=cast(BillingStore, TestBillingStore()),
            commerce_options=CommerceOptions(
                providers={"mock": provider_factory},
                provider_environment="test",
            ),
        )


def test_bursar_rejects_different_store_tenants() -> None:
    class CreditTenant:
        tenant_id = "00000000-0000-0000-0000-000000000001"

    class BillingTenant:
        tenant_id = "00000000-0000-0000-0000-000000000002"

    with pytest.raises(ConfigError, match="tenant IDs must match"):
        Bursar(credit_store=cast(CreditStore, CreditTenant()), billing_store=cast(BillingStore, BillingTenant()))


def test_bursar_routes_provider_events_through_billing_service(monkeypatch):
    bursar = Bursar(
        credit_store=cast(CreditStore, object()),
        billing_store=cast(BillingStore, object()),
    )
    event = cast(BillingEvent, object())
    ingest = Mock()
    monkeypatch.setattr(bursar.require_billing(), "ingest_billing_event", ingest)
    assert bursar.ingest_billing_event(event) is ingest.return_value
    ingest.assert_called_once_with(event)


def test_bursar_public_facade_emits_typed_errors():
    store = SimpleNamespace(get_active_catalog=lambda: None)
    bursar = Bursar(credit_store=cast(CreditStore, store))
    with pytest.raises(CatalogNotLoadedError):
        bursar.catalog.get_config()
    with pytest.raises(CapabilityNotConfiguredError):
        bursar.ingest_billing_event(cast(Any, {}))
    with pytest.raises(CapabilityNotConfiguredError):
        bursar.require_billing()
    with pytest.raises(CommerceNotConfiguredError):
        bursar.require_commerce()

    class EmptyStore:
        def provision_subject_account(self, *_args):
            raise ConfigError("The active catalog has no default account plan")

    accounts = AccountService(cast(CreditStore, EmptyStore()))
    with pytest.raises(ConfigError):
        accounts.on_account_created("user-1", "signup:user-1")


def test_public_view_applies_availability(monkeypatch):
    from datetime import UTC, datetime

    from bursar.config import load_config_from_dict

    raw = {
        "version": 1,
        "commerce": {
            "providers": {"stripe": {"type": "stripe"}},
            "offers": {
                "pack": {
                    "type": "topup",
                    "display_name": "Pack",
                    "price": {"amount_minor": 100, "currency": "USD"},
                    "providers": {"stripe": {"price_id": {"live": "price_1"}}},
                    "credits_per_unit": "10",
                    "bucket": "default",
                    "availability": {
                        "starts_at": "2025-01-01T00:00:00Z",
                        "ends_at": "2025-02-01T00:00:00Z",
                        "regions": ["IN"],
                    },
                }
            },
        },
    }
    config = load_config_from_dict(raw)
    catalog = CatalogService(cast(CreditStore, object()))
    monkeypatch.setattr(catalog, "get_config", lambda: config)
    start = datetime(2025, 1, 1, tzinfo=UTC)
    assert len(catalog.public_view(region="IN", at=start)["topups"]) == 1
    assert not catalog.public_view(at=start)["topups"]
    assert not catalog.public_view(region="US", at=start)["topups"]
    assert not catalog.public_view(region="IN", at=datetime(2025, 2, 1, tzinfo=UTC))["topups"]
    assert not catalog.public_view(region="IN", at=datetime(2024, 12, 31, tzinfo=UTC))["topups"]
    assert len(config.commerce.offers) == 1
    with pytest.raises(ValueError, match="timezone-aware"):
        catalog.public_view(at=datetime(2025, 1, 1))  # noqa: DTZ001 -- exercises rejection of naive timestamps
    scoped = CatalogService(cast(CreditStore, object()))
    scoped._configure_storefront("live", {"dodo"})
    monkeypatch.setattr(scoped, "get_config", lambda: config)
    assert not scoped.public_view(region="IN", at=start)["topups"]
    scoped = CatalogService(cast(CreditStore, object()))
    scoped._configure_storefront("test", {"stripe"})
    monkeypatch.setattr(scoped, "get_config", lambda: config)
    assert not scoped.public_view(region="IN", at=start)["topups"]
    scoped = CatalogService(cast(CreditStore, object()))
    scoped._configure_storefront("live", {"stripe"})
    monkeypatch.setattr(scoped, "get_config", lambda: config)
    assert len(scoped.public_view(region="IN", at=start)["topups"]) == 1


@pytest.mark.parametrize("source", ["analytics", "usage_store"])
@pytest.mark.parametrize("mismatch", ["tenant_id", "provider_environment"])
def test_rejects_usage_reads_from_a_different_scope(source: str, mismatch: str) -> None:
    from bursar import CreditsServiceOptions

    store = Mock(spec=CreditStore, tenant_id="00000000-0000-0000-0000-000000000001", provider_environment="test")
    reads = Mock(spec=CreditStore, tenant_id=store.tenant_id, provider_environment=store.provider_environment)
    reads.tenant_id = "00000000-0000-0000-0000-000000000002" if mismatch == "tenant_id" else store.tenant_id
    reads.provider_environment = "live" if mismatch == "provider_environment" else store.provider_environment
    options = CreditsServiceOptions.model_validate({source: reads})
    error = "tenant IDs" if mismatch == "tenant_id" else "provider environments"
    with pytest.raises(ConfigError, match=error):
        Bursar(credit_store=store, credits_options=options)
    with pytest.raises(ConfigError, match=error):
        CreditsService(store, options=options)


def test_custom_store_scope_is_checked_against_billing_when_credit_store_is_unscoped() -> None:
    from bursar import CreditsServiceOptions

    reads = Mock(spec=CreditStore, tenant_id="00000000-0000-0000-0000-000000000001")
    billing = Mock(spec=BillingStore, tenant_id="00000000-0000-0000-0000-000000000002")
    with pytest.raises(ConfigError, match="tenant IDs"):
        Bursar(
            credit_store=Mock(spec=CreditStore),
            billing_store=billing,
            credits_options=CreditsServiceOptions(analytics=reads),
        )


def test_billing_options_cannot_override_owned_provisioning_or_use_infinite_grace() -> None:
    with pytest.raises(ValueError, match="provisioning"):
        BillingServiceOptions.model_validate({"provisioning": object()})
    with pytest.raises(ValueError, match="past_due_grace_period_ms"):
        BillingServiceOptions(past_due_grace_period_ms=float("inf"))


def test_usage_reversal_validates_success_and_conflict() -> None:
    from bursar import IdempotencyConflictError, StoreError, UsageChargeReversal

    store = Mock(spec=CreditStore)
    credits = CreditsService(store)
    store.reverse_usage_charge.return_value = UsageChargeReversal(
        reversal_id=None,
        refund_entry_id=None,
        refunded_amount=None,
        allowance_restored=None,
        replayed=False,
        error_code=None,
    )
    with pytest.raises(StoreError, match="missing committed fields"):
        credits.reverse_usage_charge("user", "charge", "key")
    store.reverse_usage_charge.return_value.error_code = "idempotency_conflict"
    with pytest.raises(IdempotencyConflictError):
        credits.reverse_usage_charge("user", "charge", "key")

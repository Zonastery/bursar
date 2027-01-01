"""Database-owned recharge eligibility and recovery."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from decimal import Decimal
from typing import Literal
from unittest.mock import AsyncMock

import psycopg2
import pytest

from bursar.billing.contracts import AutoRechargeAttemptUpdate
from bursar.billing.postgres.store import PostgresBillingStore
from bursar.billing.types import BillingEvent, BillingEventType, BillingPaymentInfo, ProviderRef
from bursar.bursar import Bursar
from bursar.commerce import AutoRechargeEnableInput, AutoRechargeInput, CommerceOptions
from bursar.credits.service_types import ReserveOptions
from bursar.errors import AutoRechargeNotConfiguredError, AutoRechargeTermsOutOfRangeError
from bursar.providers.types import SavedPaymentChargeParams, SavedPaymentChargeResult
from tests.conftest import TEST_TENANT_ID
from tests.test_commerce_integration import CONFIG, USER_ID, USER_ID2, USER_ID3, IntegrationMockProvider, _now

pytestmark = pytest.mark.integration


def make_bursar(pg_database_url: str, pg_store: object, config: dict | None = None):
    store = PostgresBillingStore(pg_database_url, tenant_id=TEST_TENANT_ID, provider_environment="test")
    provider = IntegrationMockProvider(event_sink=None)  # type: ignore[arg-type]
    bursar = Bursar(
        credit_store=pg_store,  # type: ignore[arg-type]
        billing_store=store,
        commerce_options=CommerceOptions(provider_environment="test", providers={"stripe": lambda _: provider}),
    )
    bursar.catalog.publish_and_activate(config or CONFIG)
    store.upsert_billing_customer("stripe", "cus_auto_recharge", USER_ID, "auto@example.com")
    return bursar, store, provider


def sql(pg_database_url: str, query: str, args: tuple = ()):
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        cursor.execute(query, args)
        return cursor.fetchall() if cursor.description else None


def payment_event(user_id: str, attempt_id: str, payment_id: str, *, succeeded: bool) -> BillingEvent:
    return BillingEvent(
        provider="stripe",
        event_id=f"{payment_id}_{'success' if succeeded else 'failure'}",
        event_type=BillingEventType.payment_succeeded if succeeded else BillingEventType.payment_failed,
        occurred_at=_now(),
        account_id=user_id,
        metadata={"auto_recharge_attempt_id": attempt_id},
        payment=BillingPaymentInfo(
            provider_payment_id=payment_id,
            amount_minor=500,
            tax_minor=0,
            currency="USD",
            refs=ProviderRef(price_id="price_topup_500"),
            purpose="credit_topup",
            status="succeeded" if succeeded else "failed",
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("response_lost", [False, True])
async def test_webhook_before_provider_response_settles_once(
    pg_database_url: str, pg_store: object, response_lost: bool
) -> None:
    bursar, store, provider = make_bursar(pg_database_url, pg_store)
    try:
        assert bursar.commerce is not None
        assert store.enable_auto_recharge(USER_ID, "stripe", None, None, None) == "enabled"
        captured: list[str] = []

        async def charge(params: SavedPaymentChargeParams) -> SavedPaymentChargeResult:
            attempt_id = params.metadata["auto_recharge_attempt_id"]
            captured.append(attempt_id)
            if response_lost:
                raise RuntimeError("provider response lost")
            assert bursar.ingest_billing_event(
                payment_event(USER_ID, attempt_id, "early_payment", succeeded=True)
            ).handled
            return SavedPaymentChargeResult(
                provider_payment_id="early_payment", status="processing", amount_minor=500, currency="USD"
            )

        provider.charge_saved_payment_method = charge
        if response_lost:
            with pytest.raises(RuntimeError, match="response lost"):
                await bursar.commerce.auto_recharge.process_if_needed(AutoRechargeInput(account_id=USER_ID))
            assert sql(
                pg_database_url,
                "SELECT state, provider_attempt_id FROM bursar.billing_auto_recharge_attempts WHERE id=%s",
                (captured[0],),
            ) == [("unknown", None)]
            revised = deepcopy(CONFIG)
            revised["commerce"]["offers"]["standard_topup"]["price"]["amount_minor"] = 600
            revised["commerce"]["offers"]["standard_topup"]["credits_per_unit"] = "200"
            bursar.catalog.publish_and_activate(revised)
            assert bursar.ingest_billing_event(
                payment_event(USER_ID, captured[0], "early_payment", succeeded=True)
            ).handled
        else:
            assert (
                await bursar.commerce.auto_recharge.process_if_needed(AutoRechargeInput(account_id=USER_ID))
            ).outcome == "submitted"
        assert bursar.credits.get_balance(USER_ID).balance == 100
        assert sql(
            pg_database_url,
            "SELECT state, provider_attempt_id FROM bursar.billing_auto_recharge_attempts WHERE id=%s",
            (captured[0],),
        ) == [("succeeded", "early_payment")]
    finally:
        store.close()


def test_failure_then_different_success_and_late_failure(pg_database_url: str, pg_store: object) -> None:
    bursar, store, _ = make_bursar(pg_database_url, pg_store)
    try:
        assert store.enable_auto_recharge(USER_ID, "stripe", None, None, None) == "enabled"
        attempt = store.claim_auto_recharge_attempt(USER_ID)
        assert attempt is not None
        assert bursar.ingest_billing_event(
            payment_event(USER_ID, attempt.id, "declined_payment", succeeded=False)
        ).handled
        assert sql(
            pg_database_url,
            "SELECT state, provider_attempt_id FROM bursar.billing_auto_recharge_attempts WHERE id=%s",
            (attempt.id,),
        ) == [("failed", "declined_payment")]
        success = payment_event(USER_ID, attempt.id, "successful_payment", succeeded=True)
        assert bursar.ingest_billing_event(success).handled
        assert bursar.ingest_billing_event(success).action == "duplicate"
        assert bursar.ingest_billing_event(payment_event(USER_ID, attempt.id, "late_decline", succeeded=False)).handled
        assert bursar.credits.get_balance(USER_ID).balance == 100
        assert sql(
            pg_database_url,
            "SELECT state, provider_attempt_id FROM bursar.billing_auto_recharge_attempts WHERE id=%s",
            (attempt.id,),
        ) == [("succeeded", "successful_payment")]
        assert sql(
            pg_database_url, "SELECT count(*) FROM bursar.billing_credit_grants WHERE subject_id=%s", (USER_ID,)
        ) == [(1,)]
    finally:
        store.close()


@pytest.mark.parametrize("identity", ["unknown", "other_subject", "malformed"])
def test_invalid_attempt_metadata_does_not_prevent_payment(
    pg_database_url: str, pg_store: object, identity: str
) -> None:
    bursar, store, _ = make_bursar(pg_database_url, pg_store)
    try:
        assert store.enable_auto_recharge(USER_ID2, "stripe", None, None, None) == "enabled"
        other = store.claim_auto_recharge_attempt(USER_ID2)
        assert other is not None
        assert not store.update_auto_recharge_attempt(
            AutoRechargeAttemptUpdate(user_id=USER_ID, id=other.id, state="failed")
        )
        attempt_id = {
            "unknown": "00000000-0000-0000-0000-000000000099",
            "other_subject": other.id,
            "malformed": "not-a-uuid",
        }[identity]
        revised = deepcopy(CONFIG)
        revised["commerce"]["offers"]["standard_topup"]["price"]["amount_minor"] = 600
        revised["commerce"]["offers"]["standard_topup"]["credits_per_unit"] = "200"
        bursar.catalog.publish_and_activate(revised)
        event = payment_event(USER_ID, attempt_id, f"ordinary_{identity}", succeeded=True)
        assert event.payment is not None
        event.payment.amount_minor = 600
        assert bursar.ingest_billing_event(event).handled
        assert bursar.credits.get_balance(USER_ID).balance == 200
        assert sql(
            pg_database_url,
            "SELECT state, provider_attempt_id FROM bursar.billing_auto_recharge_attempts WHERE id=%s",
            (other.id,),
        ) == [("claimed", None)]
    finally:
        store.close()


@pytest.mark.parametrize("state", ["processing", "action_required"])
def test_expired_long_running_attempt_closed_on_claim(
    pg_database_url: str, pg_store: object, state: Literal["processing", "action_required"]
) -> None:
    config = deepcopy(CONFIG)
    config["commerce"]["auto_recharge"]["limits"]["max_consecutive_failures"] = 1
    _, store, _ = make_bursar(pg_database_url, pg_store, config)
    try:
        assert store.enable_auto_recharge(USER_ID, "stripe", None, None, None) == "enabled"
        attempt = store.claim_auto_recharge_attempt(USER_ID)
        assert attempt is not None
        assert store.update_auto_recharge_attempt(
            AutoRechargeAttemptUpdate(user_id=USER_ID, id=attempt.id, state=state)
        )
        sql(
            pg_database_url,
            "UPDATE bursar.billing_auto_recharge_attempts SET created_at=now()-interval '6 days' WHERE id=%s",
            (attempt.id,),
        )
        status = store.get_auto_recharge_status(USER_ID, "stripe")
        assert status is not None and status.pending_attempt_id == attempt.id and status.recharges_in_window == 1
        assert store.claim_auto_recharge_attempt(USER_ID) is None
        sql(
            pg_database_url,
            "UPDATE bursar.billing_auto_recharge_attempts SET created_at=now()-interval '8 days' WHERE id=%s",
            (attempt.id,),
        )
        status = store.get_auto_recharge_status(USER_ID, "stripe")
        assert status is not None and status.pending_attempt_id is None and status.recharges_in_window == 0
        assert store.update_auto_recharge_attempt(
            AutoRechargeAttemptUpdate(user_id=USER_ID, id=attempt.id, state="processing")
        )
        assert sql(
            pg_database_url, "SELECT state FROM bursar.billing_auto_recharge_attempts WHERE id=%s", (attempt.id,)
        ) == [(state,)]
        assert store.claim_auto_recharge_attempt(USER_ID) is None
        assert sql(
            pg_database_url,
            "SELECT state, failure_code FROM bursar.billing_auto_recharge_attempts WHERE id=%s",
            (attempt.id,),
        ) == [("failed", "payment_not_completed")]
        status = store.get_auto_recharge_status(USER_ID, "stripe")
        assert status is not None and status.suspended_reason == "payment_failed"
        assert sql(
            pg_database_url,
            "SELECT consecutive_failures FROM bursar.billing_auto_recharge_profiles WHERE subject_id=%s",
            (USER_ID,),
        ) == [(1,)]
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["retry", "enable"])
@pytest.mark.parametrize("next_status", ["processing", "requires_customer_action"])
async def test_customer_retry_closes_action_and_accepts_old_success(
    pg_database_url: str,
    pg_store: object,
    method: str,
    next_status: Literal["processing", "requires_customer_action"],
) -> None:
    bursar, store, provider = make_bursar(pg_database_url, pg_store)
    try:
        assert bursar.commerce is not None
        provider.charges[:] = [
            SavedPaymentChargeResult(
                provider_payment_id="action_payment",
                status="requires_customer_action",
                amount_minor=500,
                currency="USD",
            ),
            SavedPaymentChargeResult(
                provider_payment_id="retry_payment", status=next_status, amount_minor=500, currency="USD"
            ),
        ]
        first = await bursar.commerce.auto_recharge.enable(AutoRechargeEnableInput(account_id=USER_ID))
        assert first is not None and first.pending_attempt_id is not None and first.state == "paused"
        if method == "retry":
            result = await bursar.commerce.auto_recharge.retry(AutoRechargeInput(account_id=USER_ID))
            assert result.outcome == ("submitted" if next_status == "processing" else "action_required")
        else:
            await bursar.commerce.auto_recharge.enable(AutoRechargeEnableInput(account_id=USER_ID))
        current = await bursar.commerce.auto_recharge.get_status(USER_ID)
        assert current is not None and current.pending_attempt_id != first.pending_attempt_id
        expected_decision = "already_processing" if next_status == "processing" else "paused"
        assert current.decision == expected_decision
        assert sql(
            pg_database_url,
            "SELECT state, failure_code FROM bursar.billing_auto_recharge_attempts WHERE id=%s",
            (first.pending_attempt_id,),
        ) == [("failed", "customer_retry")]
        assert sql(
            pg_database_url,
            "SELECT consecutive_failures FROM bursar.billing_auto_recharge_profiles WHERE subject_id=%s",
            (USER_ID,),
        ) == [(0,)]
        assert bursar.ingest_billing_event(
            payment_event(USER_ID, first.pending_attempt_id, "action_payment", succeeded=True)
        ).handled
        assert bursar.credits.get_balance(USER_ID).balance == 100
        assert sql(
            pg_database_url,
            "SELECT state FROM bursar.billing_auto_recharge_attempts WHERE id=%s",
            (first.pending_attempt_id,),
        ) == [("succeeded",)]
        assert store.auto_recharge_decision(USER_ID) == expected_decision
        after = await bursar.commerce.auto_recharge.get_status(USER_ID)
        assert after is not None and after.pending_attempt_id == current.pending_attempt_id
        if next_status == "requires_customer_action":
            assert after.suspended_reason == "action_required"
    finally:
        store.close()


def test_processing_stays_open_across_resume_and_enable(pg_database_url: str, pg_store: object) -> None:
    _, store, _ = make_bursar(pg_database_url, pg_store)
    try:
        assert store.enable_auto_recharge(USER_ID, "stripe", None, None, None) == "enabled"
        attempt = store.claim_auto_recharge_attempt(USER_ID)
        assert attempt is not None
        assert store.update_auto_recharge_attempt(
            AutoRechargeAttemptUpdate(user_id=USER_ID, id=attempt.id, state="processing")
        )
        assert store.resume_auto_recharge(USER_ID)
        assert store.enable_auto_recharge(USER_ID, "stripe", None, None, None) == "enabled"
        assert store.auto_recharge_decision(USER_ID) == "already_processing"
        assert store.claim_auto_recharge_attempt(USER_ID) is None
        assert sql(
            pg_database_url, "SELECT state FROM bursar.billing_auto_recharge_attempts WHERE id=%s", (attempt.id,)
        ) == [("processing",)]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_allowance_and_active_holds_determine_spendable(pg_database_url: str, pg_store: object) -> None:
    config = deepcopy(CONFIG)
    config["plans"]["starter"]["credit_allowance"] = {
        "amount": "1200",
        "priority": 5,
        "window": {"type": "calendar", "unit": "month", "count": 1, "timezone": "UTC"},
    }
    bursar, store, provider = make_bursar(pg_database_url, pg_store, config)
    try:
        bursar.credits.set_user_plan(USER_ID, "starter")
        bursar.credits.add_credits(USER_ID, Decimal("100"), idempotency_key="seed")
        assert bursar.commerce is not None
        provider.charge_saved_payment_method = AsyncMock(wraps=provider.charge_saved_payment_method)
        status = await bursar.commerce.auto_recharge.enable(AutoRechargeEnableInput(account_id=USER_ID))
        assert status is not None and status.decision == "above_threshold"
        provider.charge_saved_payment_method.assert_not_awaited()
        assert store.auto_recharge_decision(USER_ID) == "above_threshold"
        bursar.credits.reserve(
            USER_ID, Decimal("400"), ReserveOptions(idempotency_key="hold", operation_type="completion")
        )
        assert store.auto_recharge_decision(USER_ID) == "due"
        result = await bursar.commerce.auto_recharge.process_if_needed(AutoRechargeInput(account_id=USER_ID))
        assert result.outcome == "submitted"
        provider.charge_saved_payment_method.assert_awaited_once()
        assert store.auto_recharge_decision(USER_ID) == "already_processing"
    finally:
        store.close()


@pytest.mark.parametrize("state", ["claimed", "unknown"])
def test_stale_attempt_counts_as_failure_and_can_pause(
    pg_database_url: str, pg_store: object, state: Literal["claimed", "unknown"]
) -> None:
    config = deepcopy(CONFIG)
    config["commerce"]["auto_recharge"]["limits"]["max_consecutive_failures"] = 1
    config["commerce"]["auto_recharge"]["limits"]["max_purchases"] = 1
    bursar, store, _ = make_bursar(pg_database_url, pg_store, config)
    try:
        assert store.enable_auto_recharge(USER_ID, "stripe", None, None, None) == "enabled"
        attempt = store.claim_auto_recharge_attempt(USER_ID)
        assert attempt is not None
        store.update_auto_recharge_attempt(
            AutoRechargeAttemptUpdate(
                user_id=USER_ID,
                id=attempt.id,
                state=state,
                provider_attempt_id="late_payment" if state == "claimed" else None,
            )
        )
        sql(
            pg_database_url,
            "UPDATE bursar.billing_auto_recharge_attempts SET created_at=now()-interval '25 hours' WHERE id=%s",
            (attempt.id,),
        )
        sql(
            pg_database_url,
            "UPDATE bursar.billing_auto_recharge_profiles "
            "SET last_attempt_at=now()-interval '25 hours' WHERE subject_id=%s",
            (USER_ID,),
        )
        assert store.auto_recharge_decision(USER_ID) == "due"
        assert store.claim_auto_recharge_attempt(USER_ID) is None
        status = store.get_auto_recharge_status(USER_ID, "stripe")
        assert status is not None and status.decision == "paused" and status.suspended_reason == "payment_failed"
        assert sql(
            pg_database_url,
            "SELECT state, failure_code FROM bursar.billing_auto_recharge_attempts WHERE id=%s",
            (attempt.id,),
        ) == [("failed", "outcome_unknown")]
        assert sql(
            pg_database_url,
            "SELECT consecutive_failures FROM bursar.billing_auto_recharge_profiles WHERE subject_id=%s",
            (USER_ID,),
        ) == [(1,)]
        result = bursar.ingest_billing_event(
            BillingEvent(
                provider="stripe",
                event_id="late_payment_event",
                event_type=BillingEventType.payment_succeeded,
                occurred_at=_now(),
                account_id=USER_ID,
                metadata={"auto_recharge_attempt_id": attempt.id},
                payment=BillingPaymentInfo(
                    provider_payment_id="late_payment",
                    amount_minor=500,
                    tax_minor=0,
                    currency="USD",
                    refs=ProviderRef(price_id="price_topup_500"),
                    purpose="credit_topup",
                    status="succeeded",
                ),
            )
        )
        assert result.handled
        assert bursar.credits.get_balance(USER_ID).balance == 100
        assert sql(
            pg_database_url, "SELECT state FROM bursar.billing_auto_recharge_attempts WHERE id=%s", (attempt.id,)
        ) == [("succeeded",)]
    finally:
        store.close()


@pytest.mark.parametrize(
    ("change", "admitted"),
    [
        ("unrelated", True),
        ("restricted", False),
        ("expired", False),
        ("future", False),
        ("removed_policy", False),
        ("changed_product", False),
        ("changed_terms", False),
        ("reordered", True),
        ("changed_default_quantity", True),
        ("threshold_outside_range", False),
    ],
)
def test_claim_reconciles_saved_topup_against_active_catalog(
    pg_database_url: str, pg_store: object, change: str, admitted: bool
) -> None:
    bursar, store, _ = make_bursar(pg_database_url, pg_store)
    try:
        assert store.enable_auto_recharge(USER_ID, "stripe", None, None, None) == "enabled"
        if change == "removed_policy":
            enrolled = store.get_auto_recharge_status(USER_ID, None)
            assert enrolled is not None and enrolled.enabled and enrolled.provider == "stripe"
        updated = deepcopy(CONFIG)
        offers = updated["commerce"]["offers"]
        offer = offers["standard_topup"]
        if change == "unrelated":
            updated["plans"]["starter"]["display_name"] = "Starter revised"
        elif change == "restricted":
            offer["availability"] = {"regions": ["IN"]}
        elif change == "expired":
            offer["availability"] = {"ends_at": "2000-01-01T00:00:00Z"}
        elif change == "future":
            offer["availability"] = {"starts_at": "2099-01-01T00:00:00Z"}
        elif change == "removed_policy":
            updated["commerce"].pop("auto_recharge")
        elif change == "changed_default_quantity":
            updated["commerce"]["auto_recharge"]["quantity"]["default"] = 2
        elif change == "threshold_outside_range":
            updated["commerce"]["auto_recharge"]["balance_below"].update(maximum="500", default="500")
        elif change == "changed_terms":
            offer["price"]["amount_minor"] = 600
        elif change == "changed_product":
            offer["providers"]["stripe"]["price_id"] = "changed_price"
        elif change == "reordered":
            offers["other_topup"] = deepcopy(offer)
            offers["other_topup"]["providers"]["stripe"]["price_id"] = "other_price"
            updated["commerce"]["auto_recharge"]["eligible_topups"] = ["other_topup", "standard_topup"]
        bursar.catalog.publish_and_activate(updated)
        assert (store.claim_auto_recharge_attempt(USER_ID) is not None) is admitted
        if not admitted:
            assert store.auto_recharge_decision(USER_ID) == "terms_changed"
        if change == "removed_policy":
            assert store.get_auto_recharge_status(USER_ID, "stripe") is None
            assert store.get_auto_recharge_status(USER_ID, None) is None
            assert store.disable_auto_recharge(USER_ID)
            assert store.auto_recharge_decision(USER_ID) == "disabled"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_custom_terms_and_changed_terms_status(pg_database_url: str, pg_store: object) -> None:
    bursar, store, _ = make_bursar(pg_database_url, pg_store)
    try:
        assert bursar.commerce is not None
        assert store.get_auto_recharge_status(USER_ID, None) is None
        defaults = await bursar.commerce.auto_recharge.get_status(USER_ID)
        assert defaults is not None and not defaults.enabled and defaults.decision == "disabled"
        assert defaults.topup_key == "standard_topup" and defaults.quantity == 1 and defaults.threshold_credits == 1000
        with pytest.raises(AutoRechargeTermsOutOfRangeError):
            await bursar.commerce.auto_recharge.enable(AutoRechargeEnableInput(account_id=USER_ID, quantity=4))
        with pytest.raises(AutoRechargeTermsOutOfRangeError):
            await bursar.commerce.auto_recharge.enable(
                AutoRechargeEnableInput(account_id=USER_ID, threshold=Decimal("99"))
            )
        with pytest.raises(AutoRechargeNotConfiguredError):
            await bursar.commerce.auto_recharge.enable(AutoRechargeEnableInput(account_id=USER_ID, topup_key="missing"))
        status = await bursar.commerce.auto_recharge.enable(
            AutoRechargeEnableInput(account_id=USER_ID, quantity=2, threshold=Decimal("500"))
        )
        assert status is not None and status.quantity == 2 and status.threshold_credits == 500
        updated = deepcopy(CONFIG)
        updated["commerce"]["offers"]["standard_topup"]["price"]["amount_minor"] = 600
        bursar.catalog.publish_and_activate(updated)
        status = await bursar.commerce.auto_recharge.get_status(USER_ID)
        assert status is not None and status.suspended_reason == "terms_changed"
        assert (
            await bursar.commerce.auto_recharge.process_if_needed(AutoRechargeInput(account_id=USER_ID))
        ).outcome == "terms_changed"
        assert not store.resume_auto_recharge(USER_ID)
        assert store.enable_auto_recharge(USER_ID, "stripe", None, 2, Decimal("500")) == "enabled"
        assert store.auto_recharge_decision(USER_ID) == "already_processing"
        assert store.disable_auto_recharge(USER_ID)
        assert store.get_auto_recharge_status(USER_ID, None) is None
    finally:
        store.close()


def test_concurrent_claims_admit_only_one(pg_database_url: str, pg_store: object) -> None:
    _, store, _ = make_bursar(pg_database_url, pg_store)
    try:
        assert store.enable_auto_recharge(USER_ID, "stripe", None, None, None) == "enabled"
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(store.claim_auto_recharge_attempt, [USER_ID, USER_ID]))
        assert sum(result is not None for result in results) == 1
    finally:
        store.close()


@pytest.mark.asyncio
async def test_missing_card_pauses_and_retry_resumes(pg_database_url: str, pg_store: object) -> None:
    bursar, store, provider = make_bursar(pg_database_url, pg_store)
    try:
        assert bursar.commerce is not None
        assert store.enable_auto_recharge(USER_ID, "stripe", None, None, None) == "enabled"
        list_cards = provider.list_payment_methods
        provider.list_payment_methods = AsyncMock(return_value=[])
        result = await bursar.commerce.auto_recharge.process_if_needed(AutoRechargeInput(account_id=USER_ID))
        assert result.outcome == "payment_method_required"
        status = await bursar.commerce.auto_recharge.get_status(USER_ID)
        assert status is not None and status.suspended_reason == "payment_method_required"
        assert (
            await bursar.commerce.auto_recharge.process_if_needed(AutoRechargeInput(account_id=USER_ID))
        ).outcome == "paused"
        provider.list_payment_methods.assert_awaited_once()
        provider.list_payment_methods = list_cards
        assert (await bursar.commerce.auto_recharge.retry(AutoRechargeInput(account_id=USER_ID))).outcome == "submitted"
    finally:
        store.close()


def test_small_topups_wait_for_cooldown_and_respect_limit(pg_database_url: str, pg_store: object) -> None:
    config = deepcopy(CONFIG)
    config["commerce"]["auto_recharge"]["limits"]["max_purchases"] = 2
    bursar, store, _ = make_bursar(pg_database_url, pg_store, config)
    try:
        assert store.enable_auto_recharge(USER_ID, "stripe", None, None, None) == "enabled"
        for number in (1, 2):
            attempt = store.claim_auto_recharge_attempt(USER_ID)
            assert attempt is not None
            payment_id = f"small_payment_{number}"
            store.update_auto_recharge_attempt(
                AutoRechargeAttemptUpdate(
                    user_id=USER_ID,
                    id=attempt.id,
                    state="processing",
                    provider_attempt_id=payment_id,
                )
            )
            result = bursar.ingest_billing_event(
                BillingEvent(
                    provider="stripe",
                    event_id=f"small_event_{number}",
                    event_type=BillingEventType.payment_succeeded,
                    occurred_at=_now(),
                    account_id=USER_ID,
                    metadata={"auto_recharge_attempt_id": attempt.id},
                    payment=BillingPaymentInfo(
                        provider_payment_id=payment_id,
                        amount_minor=500,
                        tax_minor=0,
                        currency="USD",
                        refs=ProviderRef(price_id="price_topup_500"),
                        purpose="credit_topup",
                        status="succeeded",
                    ),
                )
            )
            assert result.handled
            assert store.auto_recharge_decision(USER_ID) == "cooling_down"
            assert store.claim_auto_recharge_attempt(USER_ID) is None
            sql(
                pg_database_url,
                "UPDATE bursar.billing_auto_recharge_profiles "
                "SET last_attempt_at=now()-interval '2 hours' WHERE subject_id=%s",
                (USER_ID,),
            )
        assert bursar.credits.get_balance(USER_ID).balance == 200
        assert store.auto_recharge_decision(USER_ID) == "limit_reached"
        assert store.claim_auto_recharge_attempt(USER_ID) is None
    finally:
        store.close()


@pytest.mark.asyncio
async def test_sweep_skips_not_due_and_continues_after_provider_failure(pg_database_url: str, pg_store: object) -> None:
    bursar, store, provider = make_bursar(pg_database_url, pg_store)
    try:
        assert bursar.commerce is not None
        for user_id in (USER_ID, USER_ID2, USER_ID3):
            if user_id != USER_ID:
                store.upsert_billing_customer("stripe", f"cus_{user_id}", user_id, None)
            assert store.enable_auto_recharge(user_id, "stripe", None, None, None) == "enabled"
        bursar.credits.add_credits(USER_ID3, Decimal("2000"), idempotency_key="above")

        async def charge(params: SavedPaymentChargeParams) -> SavedPaymentChargeResult:
            if params.metadata["bursar_account_id"] == USER_ID:
                raise RuntimeError("network")
            return SavedPaymentChargeResult(
                provider_payment_id="sweep_payment", status="processing", amount_minor=500, currency="USD"
            )

        provider.charge_saved_payment_method = charge
        result = await bursar.commerce.auto_recharge.process_due(batch_size=1)
        assert (result.processed, result.errors, result.outcomes) == (2, 1, {"submitted": 1})
        assert store.auto_recharge_decision(USER_ID) == "already_processing"
        assert store.auto_recharge_decision(USER_ID2) == "already_processing"
        assert store.auto_recharge_decision(USER_ID3) == "above_threshold"
    finally:
        store.close()

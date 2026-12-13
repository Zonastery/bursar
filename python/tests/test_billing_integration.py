"""Integration tests for PostgresBillingStore + BillingService — mirrors
JavaScript tests/billing-integration.test.ts.

Tests sync/resolve round-trips, customer/subscription CRUD, event
idempotency, topup credits, and the full subscription lifecycle against a
compatible PostgreSQL database.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Barrier, Event

import psycopg2
import psycopg2.pool
import pytest
from psycopg2.extras import Json

from bursar.billing.billing_service import BillingService
from bursar.billing.contracts import (
    AutoRechargeAttemptUpdate,
    BillingCreditGrantCreate,
    BillingDisputeUpsert,
    BillingInvoiceUpsert,
    BillingPaymentUpsert,
    BillingRefundUpsert,
    CheckoutIntentCreate,
)
from bursar.billing.postgres.store import PostgresBillingStore
from bursar.billing.service_types import BillingServiceOptions
from bursar.billing.types import (
    BillingCustomerInfo,
    BillingDisputeInfo,
    BillingEvent,
    BillingEventType,
    BillingInvoiceInfo,
    BillingPaymentInfo,
    BillingPreferences,
    BillingRefundInfo,
    BillingSubscriptionChangeInput,
    BillingSubscriptionInfo,
    BillingSubscriptionState,
    BillingSubscriptionStatus,
    ProviderRef,
)
from bursar.credits.service import CreditsService
from bursar.errors import StoreError
from tests.conftest import TEST_TENANT_ID
from tests.dodo_fixtures import dodo_event_id, map_dodo_event

pytestmark = [pytest.mark.integration]

USER_ID = "00000000-0000-0000-0000-000000000001"
USER_ID2 = "00000000-0000-0000-0000-000000000002"
USER_ID3 = "00000000-0000-0000-0000-000000000003"
USER_ID4 = "00000000-0000-0000-0000-000000000004"
USER_ID5 = "00000000-0000-0000-0000-000000000005"
PROVIDER = "stripe"
CUSTOMER_ID = "cus_test123"
CUSTOMER_ID2 = "cus_test456"
SUB_ID = "sub_test789"
SUB_ID2 = "sub_test012"
PRODUCT_ID = "prod_monthly"
PRICE_ID = "price_monthly_1000"
PRICE_ID_TOPUP = "price_topup_credits"
EVENT_ID = "evt_test_001"
DODO_PRODUCT_ID = "prod_dodo_monthly"

PRICING_DICT = {
    "version": 1,
    "catalog": {"default_plan": "free"},
    "pricing": {
        "operations": {
            "inference": {
                "measures": {"tokens": {"unit": "token"}},
                "dimensions": {},
            }
        },
        "rate_cards": {
            "standard": {
                "operations": {
                    "inference": {
                        "rules": [],
                        "unmatched": {
                            "action": "charge",
                            "charge": {
                                "type": "per_unit",
                                "measure": "tokens",
                                "rate": "1",
                            },
                        },
                    }
                }
            }
        },
    },
    "credits": {
        "buckets": {
            "purchased": {
                "priority": 10,
                "expiry": {"type": "never"},
            }
        },
        "default_bucket": "purchased",
    },
    "plans": {
        "free": {
            "display_name": "Free",
            "rank": 0,
            "rate_card": "standard",
            "credit_allowance": {
                "amount": "1000",
                "priority": 5,
                "window": {
                    "type": "calendar",
                    "unit": "month",
                    "count": 1,
                    "timezone": "UTC",
                },
            },
        },
        "pro": {
            "display_name": "Pro",
            "rank": 1,
            "rate_card": "standard",
            "credit_allowance": {
                "amount": "100000",
                "priority": 5,
                "window": {
                    "type": "calendar",
                    "unit": "month",
                    "count": 1,
                    "timezone": "UTC",
                },
            },
        },
        "enterprise": {
            "display_name": "Enterprise",
            "rank": 2,
            "rate_card": "standard",
            "credit_allowance": {
                "amount": "1000000",
                "priority": 5,
                "window": {
                    "type": "calendar",
                    "unit": "month",
                    "count": 1,
                    "timezone": "UTC",
                },
            },
        },
    },
    "commerce": {
        "providers": {
            "stripe": {"type": "stripe"},
            "dodo": {"type": "dodo"},
        },
        "offers": {
            "pro_monthly": {
                "type": "subscription",
                "display_name": "Pro Monthly",
                "price": {
                    "amount_minor": 1000,
                    "currency": "USD",
                },
                "providers": {
                    "stripe": {
                        "type": "stripe_price",
                        "price_id": "price_monthly_1000",
                    },
                    "dodo": {
                        "type": "dodo_product",
                        "product_id": "prod_dodo_monthly",
                    },
                },
                "plan": "pro",
                "billing_interval": {"unit": "month", "count": 1},
            },
            "enterprise_yearly": {
                "type": "subscription",
                "display_name": "Enterprise Yearly",
                "price": {
                    "amount_minor": 10000,
                    "currency": "USD",
                },
                "providers": {
                    "stripe": {
                        "type": "stripe_price",
                        "price_id": "price_yearly_10000",
                    }
                },
                "plan": "enterprise",
                "billing_interval": {"unit": "year", "count": 1},
            },
            "cycle_grant_monthly": {
                "type": "subscription",
                "display_name": "Cycle Grant Monthly",
                "price": {
                    "amount_minor": 5000,
                    "currency": "USD",
                },
                "providers": {
                    "stripe": {
                        "type": "stripe_price",
                        "price_id": "price_cycle_grant_5000",
                    }
                },
                "plan": "pro",
                "billing_interval": {"unit": "month", "count": 1},
                "cycle_grant": {
                    "amount": "5000",
                    "bucket": "purchased",
                    "renewal": "replace_previous",
                    "expiry": {"type": "subscription_end"},
                },
            },
            "standard_topup": {
                "type": "topup",
                "display_name": "Standard Top-up",
                "price": {
                    "amount_minor": 1000,
                    "currency": "USD",
                },
                "providers": {
                    "stripe": {
                        "type": "stripe_price",
                        "price_id": "price_topup_credits",
                    }
                },
                "credits_per_unit": "1000",
                "bucket": "purchased",
                "quantity": {"minimum": 1, "maximum": 100, "default": 1},
            },
        },
    },
}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def test_invoice_pages_preserve_microsecond_boundaries_and_ownership(pg_database_url: str, pg_store: object) -> None:
    bs, _credits, service = _make_components(pg_database_url, pg_store)
    bs.upsert_billing_customer(PROVIDER, "cus_invoice_pages_python", USER_ID, None)
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        _bind_tenant(cursor)
        cursor.execute(
            """INSERT INTO bursar.billing_invoices
                (subject_id, provider, provider_invoice_id, status, amount_due_minor,
                 amount_paid_minor, currency, period_end, provider_updated_at)
                SELECT %s::uuid, %s, 'invoice-python-' || n, 'paid', 100, 100, 'USD',
                    CASE WHEN n <= 101 THEN '2026-01-01T00:00:00.123456Z'::timestamptz
                         ELSE '2026-01-01T00:00:00.123455Z'::timestamptz END,
                    '2026-01-01T00:00:00Z'::timestamptz
                FROM generate_series(1, 103) n""",
            (USER_ID, PROVIDER),
        )
    first = service.list_billing_invoices(USER_ID)
    assert len(first.items) == 100 and first.next_cursor is not None
    second = service.list_billing_invoices(USER_ID, cursor=first.next_cursor)
    assert len(second.items) == 3 and second.next_cursor is None
    assert len({item.provider_invoice_id for item in first.items + second.items}) == 103
    assert service.has_billing_invoice(USER_ID, PROVIDER, "invoice-python-103")
    assert not service.has_billing_invoice(USER_ID2, PROVIDER, "invoice-python-103")


def test_current_subscription_precedes_later_canceled_old_provider(pg_database_url: str, pg_store: object) -> None:
    bs, _credits, service = _make_components(pg_database_url, pg_store)
    for provider, subscription_id, status, instant in [
        ("stripe", "old-provider-subscription", BillingSubscriptionStatus.canceled, "2026-01-03T00:00:00Z"),
        ("dodo", "new-provider-subscription", BillingSubscriptionStatus.active, "2026-01-02T00:00:00Z"),
    ]:
        bs.upsert_billing_subscription(
            BillingSubscriptionState(
                user_id=USER_ID,
                provider=provider,
                provider_subscription_id=subscription_id,
                offer_key="pro_monthly",
                status=status,
                provider_updated_at=instant,
                cancel_at_period_end=False,
            )
        )
    current = service.get_user_subscription(USER_ID)
    assert current is not None and current.provider_subscription_id == "new-provider-subscription"


def _bind_tenant(cursor: psycopg2.extensions.cursor) -> None:
    cursor.execute(
        "SELECT set_config('bursar.tenant_id', %s, true)",
        (TEST_TENANT_ID,),
    )
    cursor.execute("SELECT set_config('bursar.provider_environment', 'test', true)")


_COMPONENT_STORES: list[PostgresBillingStore] = []


@pytest.fixture(autouse=True)
def _close_component_stores() -> Iterator[None]:
    try:
        yield
    finally:
        while _COMPONENT_STORES:
            _COMPONENT_STORES.pop().close()


def _make_components(
    pg_database_url: str,
    pg_store: object,
) -> tuple[PostgresBillingStore, CreditsService, BillingService]:
    bs = PostgresBillingStore(
        pg_database_url,
        tenant_id=TEST_TENANT_ID,
        provider_environment="test",
    )
    _COMPONENT_STORES.append(bs)
    cm = CreditsService(store=pg_store)  # type: ignore[arg-type]
    cm.catalog.publish_and_activate(PRICING_DICT)
    sink = BillingService(bs, provisioning=cm)
    return bs, cm, sink


# ── Sync + Resolve ─────────────────────────────────────────────────────


class TestBillingSync:
    def test_config_sync_roundtrip(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        offer = bs.resolve_billing_offer(PROVIDER, product_id=None, price_id=PRICE_ID)
        assert offer is not None
        assert offer.offer_key == "pro_monthly"
        assert offer.plan == "pro"

    def test_config_resolves_same_offer_by_product_id(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        offer = bs.resolve_billing_offer("dodo", product_id=DODO_PRODUCT_ID, price_id=None)
        assert offer is not None
        assert offer.offer_key == "pro_monthly"
        assert offer.plan == "pro"

    def test_topup_config_roundtrip(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        topup = bs.resolve_credit_topup(PROVIDER, product_id=None, price_id=PRICE_ID_TOPUP)
        assert topup is not None
        assert topup.topup_key == "standard_topup"
        assert topup.credits_per_unit == 1000

    def test_unresolved_offer_returns_null(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        assert bs.resolve_billing_offer(PROVIDER, product_id=None, price_id="nonexistent") is None

    def test_resolve_billing_offer_no_match(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        assert bs.resolve_billing_offer("nonexistent_provider", product_id=None, price_id=PRICE_ID) is None


# ── Checkout intent idempotency ───────────────────────────────────────


class TestCheckoutIntentIdempotency:
    def test_terminal_checkout_replay_does_not_reopen_provider_attempt(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        _make_components(pg_database_url, pg_store)
        first_expiry = datetime.now(UTC) + timedelta(hours=1)
        retry_expiry = first_expiry + timedelta(hours=1)
        digest = "11" * 32

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT id, provider_session_id, checkout_url FROM bursar.create_checkout_intent(
                    %s::uuid, %s, %s, %s, %s, decode(%s, 'hex'), %s::timestamptz
                )
                """,
                (
                    USER_ID,
                    PROVIDER,
                    "checkout-terminal-replay",
                    "subscription",
                    "pro_monthly",
                    digest,
                    first_expiry,
                ),
            )
            created = cursor.fetchone()
            assert created is not None and created[1:] == (None, None)
            intent_id = created[0]
            cursor.execute(
                "SELECT bursar.advance_checkout_intent(%s::uuid, NULL, %s, %s)",
                (intent_id, "session-original", "https://example.test/original"),
            )
            assert cursor.fetchone() == (True,)
            cursor.execute(
                "SELECT bursar.advance_checkout_intent(%s::uuid, 'failed', NULL, NULL)",
                (intent_id,),
            )
            assert cursor.fetchone() == (True,)

            cursor.execute(
                """
                SELECT id, status, provider_session_id, checkout_url, expires_at FROM bursar.create_checkout_intent(
                    %s::uuid, %s, %s, %s, %s, decode(%s, 'hex'), %s::timestamptz
                )
                """,
                (
                    USER_ID,
                    PROVIDER,
                    "checkout-terminal-replay",
                    "subscription",
                    "pro_monthly",
                    digest,
                    retry_expiry,
                ),
            )
            assert cursor.fetchone() == (
                intent_id,
                "failed",
                "session-original",
                "https://example.test/original",
                first_expiry,
            )

            cursor.execute(
                """
                SELECT bursar.advance_checkout_intent(
                    %s::uuid, NULL, %s, %s
                )
                """,
                (intent_id, "session-terminal-attach", "https://example.test/terminal-attach"),
            )
            assert cursor.fetchone() == (False,)

            cursor.execute(
                """
                SELECT status, provider_session_id, checkout_url, expires_at
                FROM bursar.billing_checkout_intents
                WHERE id = %s
                """,
                (intent_id,),
            )
            assert cursor.fetchone() == (
                "failed",
                "session-original",
                "https://example.test/original",
                first_expiry,
            )

    def test_checkout_replay_preserves_a_stale_operation_and_a_new_key_creates_a_fresh_intent(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        _make_components(pg_database_url, pg_store)
        digest = "22" * 32
        retry_expiry = datetime.now(UTC) + timedelta(hours=2)

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT id FROM bursar.create_checkout_intent(
                    %s::uuid, %s, %s, %s, %s, decode(%s, 'hex'), %s::timestamptz
                )
                """,
                (
                    USER_ID2,
                    PROVIDER,
                    "checkout-stale-replay",
                    "subscription",
                    "pro_monthly",
                    digest,
                    datetime.now(UTC) + timedelta(hours=1),
                ),
            )
            intent_id = cursor.fetchone()[0]  # type: ignore[reportOptionalSubscript]
            cursor.execute(
                "SELECT bursar.advance_checkout_intent(%s::uuid, NULL, %s, %s)",
                (intent_id, "session-stale", "https://example.test/stale"),
            )
            assert cursor.fetchone() == (True,)
            cursor.execute(
                """
                UPDATE bursar.billing_checkout_intents
                SET created_at = now() - interval '2 hours',
                    expires_at = now() - interval '1 hour'
                WHERE id = %s
                RETURNING status, provider_session_id, checkout_url, expires_at
                """,
                (intent_id,),
            )
            stale_row = cursor.fetchone()
            assert stale_row is not None
            assert stale_row[:3] == (
                "open",
                "session-stale",
                "https://example.test/stale",
            )
            assert stale_row[3] < datetime.now(UTC)
            cursor.execute(
                """
                SELECT id FROM bursar.create_checkout_intent(
                    %s::uuid, %s, %s, %s, %s, decode(%s, 'hex'), %s::timestamptz
                )
                """,
                (
                    USER_ID2,
                    PROVIDER,
                    "checkout-stale-replay",
                    "subscription",
                    "pro_monthly",
                    digest,
                    retry_expiry,
                ),
            )
            assert cursor.fetchone() == (intent_id,)
            cursor.execute(
                """
                SELECT status, provider_session_id, checkout_url, expires_at
                FROM bursar.billing_checkout_intents
                WHERE id = %s
                """,
                (intent_id,),
            )
            assert cursor.fetchone() == stale_row

            cursor.execute(
                "SELECT bursar.advance_checkout_intent(%s::uuid, 'expired', NULL, NULL)",
                (intent_id,),
            )
            assert cursor.fetchone() == (True,)
            cursor.execute(
                """
                SELECT id FROM bursar.create_checkout_intent(
                    %s::uuid, %s, %s, %s, %s, decode(%s, 'hex'), %s::timestamptz
                )
                """,
                (
                    USER_ID2,
                    PROVIDER,
                    "checkout-stale-replacement",
                    "subscription",
                    "pro_monthly",
                    digest,
                    retry_expiry,
                ),
            )
            fresh_intent_id = cursor.fetchone()[0]  # type: ignore[reportOptionalSubscript]
            assert fresh_intent_id != intent_id
            cursor.execute(
                """
                SELECT status, provider_session_id, checkout_url, expires_at
                FROM bursar.billing_checkout_intents
                WHERE id = %s
                """,
                (fresh_intent_id,),
            )
            assert cursor.fetchone() == ("open", None, None, retry_expiry)


# ── Auto-recharge profile ─────────────────────────────────────────────


class TestAutoRechargeProfile:
    def test_auto_recharge_records_concurrent_failure_reports_once(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        config = deepcopy(PRICING_DICT)
        config["commerce"]["auto_recharge"] = {
            "eligible_topups": ["standard_topup"],
            "balance_below": {
                "minimum": "100",
                "maximum": "5000",
                "default": "1000",
            },
            "rearm_above": "6000",
            "quantity": {"minimum": 1, "maximum": 3, "default": 1},
            "limits": {
                "max_purchases": 3,
                "window": {
                    "type": "rolling",
                    "duration": {"unit": "day", "count": 30},
                },
                "max_charge_minor": 3000,
                "cooldown": {"unit": "hour", "count": 1},
            },
        }
        CreditsService(store=pg_store).catalog.publish_and_activate(config)  # type: ignore[arg-type]

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT topup.id
                FROM bursar.catalog_topups AS topup
                JOIN bursar.catalog_revisions AS revision
                  ON revision.id = topup.catalog_revision_id
                 AND revision.status = 'active'
                WHERE topup.topup_key = 'standard_topup'
                """
            )
            topup_id = cursor.fetchone()[0]  # type: ignore[reportOptionalSubscript]
            cursor.execute(
                """
                SELECT bursar.upsert_auto_recharge_profile(
                    %s::uuid, true, %s, %s::uuid, 1, 1000,
                    3, 'day', 30, 'rolling', 'UTC'
                )
                """,
                (USER_ID, PROVIDER, topup_id),
            )
            assert cursor.fetchone() == (True,)
            cursor.execute(
                """
                SELECT enabled, provider, topup_id
                FROM bursar.billing_auto_recharge_profiles
                WHERE subject_id = %s::uuid
                """,
                (USER_ID,),
            )
            assert cursor.fetchone() == (True, PROVIDER, topup_id)
            cursor.execute("SET LOCAL ROLE bursar_client")
            cursor.execute(
                "SELECT id FROM bursar.claim_auto_recharge_attempt(%s, 'replay', %s, 1, 'standard_topup')",
                (USER_ID, PRICE_ID_TOPUP),
            )
            attempt_id = cursor.fetchone()[0]  # type: ignore[index]

        start = Barrier(2)
        failure = AutoRechargeAttemptUpdate(id=attempt_id, state="failed", provider_attempt_id="pay_replay")

        def report_failure() -> None:
            with PostgresBillingStore(pg_database_url, tenant_id=TEST_TENANT_ID, provider_environment="test") as worker:
                start.wait(timeout=10)
                worker.update_auto_recharge_attempt(failure)

        with ThreadPoolExecutor(max_workers=2) as executor:
            reports = [executor.submit(report_failure) for _ in range(2)]
            for report in reports:
                report.result(timeout=20)

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute(
                """SELECT attempt.state, profile.consecutive_failures
                   FROM bursar.billing_auto_recharge_attempts AS attempt
                   JOIN bursar.billing_auto_recharge_profiles AS profile
                     USING (tenant_id, subject_id, provider_environment)
                   WHERE attempt.id = %s""",
                (attempt_id,),
            )
            assert cursor.fetchone() == ("failed", 1)

    def test_attempt_claims_are_isolated_by_subject_and_environment(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        _make_components(pg_database_url, pg_store)

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT topup.id, topup.catalog_revision_id
                FROM bursar.catalog_topups AS topup
                JOIN bursar.catalog_revisions AS revision
                  ON revision.id = topup.catalog_revision_id
                 AND revision.status = 'active'
                WHERE topup.topup_key = 'standard_topup'
                """
            )
            topup_id, revision_id = cursor.fetchone()  # type: ignore[reportGeneralTypeIssues]
            cursor.execute(
                """
                INSERT INTO bursar.subjects(id)
                VALUES (%s::uuid), (%s::uuid)
                ON CONFLICT (tenant_id, id) DO NOTHING
                """,
                (USER_ID, USER_ID2),
            )
            cursor.execute(
                """
                INSERT INTO bursar.billing_auto_recharge_attempts(
                    subject_id,
                    provider,
                    provider_environment,
                    idempotency_key,
                    topup_id,
                    catalog_revision_id,
                    quantity,
                    window_start,
                    window_end,
                    quoted_amount_minor,
                    currency
                )
                VALUES
                    (
                        %s::uuid, %s, 'live', 'live-user-1',
                        %s::uuid, %s::uuid, 1, now(), now() + interval '1 day', 1000, 'USD'
                    ),
                    (
                        %s::uuid, %s, 'live', 'live-user-2',
                        %s::uuid, %s::uuid, 1, now(), now() + interval '1 day', 1000, 'USD'
                    ),
                    (
                        %s::uuid, %s, 'test', 'test-user-1',
                        %s::uuid, %s::uuid, 1, now(), now() + interval '1 day', 1000, 'USD'
                    )
                """,
                (
                    USER_ID,
                    PROVIDER,
                    topup_id,
                    revision_id,
                    USER_ID2,
                    PROVIDER,
                    topup_id,
                    revision_id,
                    USER_ID,
                    PROVIDER,
                    topup_id,
                    revision_id,
                ),
            )
            cursor.execute(
                """
                SELECT provider_environment, count(*)
                FROM bursar.billing_auto_recharge_attempts
                GROUP BY provider_environment
                ORDER BY provider_environment
                """
            )
            assert cursor.fetchall() == [("live", 2), ("test", 1)]
            cursor.execute("UPDATE bursar.billing_auto_recharge_attempts SET state = 'unknown'")
            cursor.execute("SELECT id FROM bursar.billing_auto_recharge_attempts WHERE idempotency_key = 'live-user-1'")
            live_id = cursor.fetchone()[0]  # type: ignore[index]
            # Read through the SDK role. The fixture owner bypasses RLS.
            cursor.execute("SET LOCAL ROLE bursar_client")
            cursor.execute("SELECT count(*) FROM bursar.billing_auto_recharge_attempts")
            assert cursor.fetchone() == (1,)
            cursor.execute("SELECT bursar.count_auto_recharge_attempts(%s, now() - interval '1 day')", (USER_ID,))
            assert cursor.fetchone() == (1,)
            cursor.execute("SELECT bursar.advance_auto_recharge_attempt(%s, 'succeeded')", (live_id,))
            assert cursor.fetchone() == ("not_found",)

    def test_entitlement_selection_is_isolated_by_environment(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        _bs, _credits, _service = _make_components(pg_database_url, pg_store)

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT offer.id, offer.catalog_revision_id
                FROM bursar.catalog_offers AS offer
                JOIN bursar.catalog_revisions AS revision
                  ON revision.id = offer.catalog_revision_id
                 AND revision.status = 'active'
                WHERE offer.offer_key = 'pro_monthly'
                """
            )
            offer_id, revision_id = cursor.fetchone()  # type: ignore[reportGeneralTypeIssues]
            cursor.execute(
                """
                INSERT INTO bursar.subjects(id)
                VALUES (%s::uuid)
                ON CONFLICT (tenant_id, id) DO NOTHING
                """,
                (USER_ID,),
            )

            subscription_ids: dict[str, str] = {}
            event_ids: dict[str, str] = {}
            for environment in ("test",):
                cursor.execute(
                    """
                    INSERT INTO bursar.billing_subscriptions(
                        subject_id,
                        provider,
                        provider_environment,
                        provider_subscription_id,
                        offer_id,
                        catalog_revision_id,
                        status,
                        provider_updated_at,
                        status_changed_at
                    )
                    VALUES (
                        %s::uuid, %s, %s, %s,
                        %s::uuid, %s::uuid, 'active',
                        '2025-01-01T00:00:00Z', '2025-01-01T00:00:00Z'
                    )
                    RETURNING id
                    """,
                    (
                        USER_ID,
                        PROVIDER,
                        environment,
                        f"sub-entitlement-{environment}",
                        offer_id,
                        revision_id,
                    ),
                )
                subscription_ids[environment] = str(cursor.fetchone()[0])  # type: ignore[index]

                cursor.execute(
                    """
                    INSERT INTO bursar.billing_events(
                        subject_id,
                        provider,
                        provider_environment,
                        provider_event_id,
                        event_type,
                        envelope_digest,
                        status,
                        completed_at
                    )
                    VALUES (
                        %s::uuid, %s, %s, %s, %s,
                        decode(repeat('00', 32), 'hex'), 'completed', now()
                    )
                    RETURNING id
                    """,
                    (
                        USER_ID,
                        PROVIDER,
                        environment,
                        f"evt-entitlement-{environment}",
                        BillingEventType.subscription_created.value,
                    ),
                )
                event_ids[environment] = str(cursor.fetchone()[0])  # type: ignore[index]

        for environment in ("test",):
            environment_store = PostgresBillingStore(
                pg_database_url,
                tenant_id=TEST_TENANT_ID,
                provider_environment=environment,
            )
            _COMPONENT_STORES.append(environment_store)
            outcome = environment_store.reconcile_subscription_entitlement(
                USER_ID,
                subscription_ids[environment],
                event_ids[environment],
                BillingSubscriptionStatus.active,
                "2025-01-01T00:00:00Z",
                None,
                True,
                "subscription_active",
            )
            assert outcome == "applied"

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT provider_environment
                FROM bursar.billing_subscriptions
                WHERE subject_id = %s::uuid
                  AND entitlement_selected_at IS NOT NULL
                  AND entitlement_deselected_at IS NULL
                ORDER BY provider_environment
                """,
                (USER_ID,),
            )
            assert cursor.fetchall() == [("test",)]

        wrong_environment = PostgresBillingStore(pg_database_url, tenant_id=TEST_TENANT_ID, provider_environment="live")
        _COMPONENT_STORES.append(wrong_environment)
        with pytest.raises(StoreError, match="environment"):
            wrong_environment.get_billing_subscription(PROVIDER, "sub-entitlement-test")


# ── Customer CRUD ─────────────────────────────────────────────────────


class TestCustomerCrud:
    def test_customer_lookup_requires_one_identity_and_limits_returned_fields(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        store, _, _ = _make_components(pg_database_url, pg_store)
        store.upsert_billing_customer(PROVIDER, CUSTOMER_ID, USER_ID, "test@example.com")
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute("SET LOCAL ROLE bursar_client")
            for args in [(USER_ID, PROVIDER, None), (None, PROVIDER, CUSTOMER_ID)]:
                cursor.execute("SELECT * FROM bursar.get_billing_customer(%s, %s, %s)", args)
                assert cursor.fetchall() == [(USER_ID, PROVIDER, CUSTOMER_ID, "test@example.com")]
            for args in [(None, None, None), (None, PROVIDER, None), (USER_ID, PROVIDER, CUSTOMER_ID)]:
                cursor.execute("SELECT * FROM bursar.get_billing_customer(%s, %s, %s)", args)
                assert cursor.fetchall() == []

    def test_customer_created_roundtrip(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        bs.upsert_billing_customer(PROVIDER, CUSTOMER_ID, USER_ID, "test@example.com")
        uid = bs.get_billing_customer(PROVIDER, CUSTOMER_ID)
        assert uid == USER_ID

    def test_customer_not_found(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        assert bs.get_billing_customer(PROVIDER, "nonexistent_cus") is None

    def test_customer_remap_to_different_user_rejected(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        bs.upsert_billing_customer(PROVIDER, CUSTOMER_ID, USER_ID)
        with pytest.raises(StoreError) as failure:
            bs.upsert_billing_customer(PROVIDER, CUSTOMER_ID, USER_ID2)
        assert failure.value.details is not None
        assert failure.value.details["sql_state"] == "23505"
        assert isinstance(failure.value.cause, psycopg2.errors.UniqueViolation)
        assert bs.get_billing_customer(PROVIDER, CUSTOMER_ID) == USER_ID

    def test_multiple_providers_same_customer_id(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        bs.upsert_billing_customer("stripe", CUSTOMER_ID, USER_ID)
        bs.upsert_billing_customer("dodo", CUSTOMER_ID, USER_ID2)
        assert bs.get_billing_customer("stripe", CUSTOMER_ID) == USER_ID
        assert bs.get_billing_customer("dodo", CUSTOMER_ID) == USER_ID2


# ── Subscription CRUD ─────────────────────────────────────────────────


class TestSubscriptionCrud:
    def test_cycle_grant_replay_preserves_original_offer_after_plan_change(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        store, _, _ = _make_components(pg_database_url, pg_store)
        state = BillingSubscriptionState(
            user_id=USER_ID,
            provider=PROVIDER,
            provider_subscription_id=SUB_ID,
            offer_key="cycle_grant_monthly",
            status=BillingSubscriptionStatus.active,
            provider_updated_at="2026-08-01T00:00:00Z",
            cancel_at_period_end=False,
        )
        store.upsert_billing_subscription(state)
        original = store.get_billing_subscription(PROVIDER, SUB_ID)
        assert original is not None and original.subscription_id and original.offer_id
        claim = store.claim_billing_event(
            PROVIDER, "evt-cycle-pin", "invoice.paid", {"invoice": {"providerInvoiceId": "invoice-cycle-pin"}}
        )
        grant = BillingCreditGrantCreate(
            subscription_id=original.subscription_id,
            configured_credits=Decimal("5000"),
            quantity=1,
            billing_event_id=claim.billing_event_id,
        )
        posted = store.grant_billing_credit(grant)
        assert posted.error_code is None and posted.ledger_entry_id and not posted.replayed
        replacement = store.resolve_billing_offer(PROVIDER, product_id=None, price_id=PRICE_ID)
        assert replacement is not None
        store.upsert_billing_subscription(
            state.model_copy(update={"offer_id": replacement.offer_id, "provider_updated_at": "2026-08-02T00:00:00Z"})
        )
        replay = store.grant_billing_credit(grant)
        assert replay.error_code is None and replay.replayed
        assert replay.ledger_entry_id == posted.ledger_entry_id
        assert replay.balance_after == posted.balance_after
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT g.offer_id, g.expiry_policy_snapshot->>'type', s.offer_id <> g.offer_id
                FROM bursar.billing_credit_grants AS g
                JOIN bursar.billing_subscriptions AS s ON s.tenant_id = g.tenant_id AND s.id = g.subscription_id
                WHERE g.ledger_entry_id = %s
                """,
                (posted.ledger_entry_id,),
            )
            assert cursor.fetchone() == (original.offer_id, "subscription_end", True)

    @pytest.mark.concurrency
    def test_change_replay_does_not_wait_for_the_change_worker(self, pg_database_url: str, pg_store: object) -> None:
        store, _, service = _make_components(pg_database_url, pg_store)
        store.upsert_billing_subscription(
            BillingSubscriptionState(
                user_id=USER_ID,
                provider=PROVIDER,
                provider_subscription_id=SUB_ID,
                offer_key="pro_monthly",
                status=BillingSubscriptionStatus.active,
                provider_updated_at="2026-08-01T00:00:00Z",
                cancel_at_period_end=False,
            )
        )
        target = service.resolve_offer(PROVIDER, price_id="price_yearly_10000")
        assert target is not None
        change = service.create_billing_subscription_change(
            BillingSubscriptionChangeInput(
                provider=PROVIDER,
                provider_subscription_id=SUB_ID,
                to_offer_id=target.offer_id,
                effective_at="2026-09-01T00:00:00Z",
                effective="renewal",
                idempotency_key="change-replay",
            )
        )
        with (
            psycopg2.connect(pg_database_url) as worker_connection,
            worker_connection.cursor() as worker,
            psycopg2.connect(pg_database_url) as replay_connection,
            replay_connection.cursor() as replay,
        ):
            _bind_tenant(worker)
            _bind_tenant(replay)
            worker.execute("SELECT id FROM bursar.billing_subscription_changes WHERE id = %s FOR UPDATE", (change.id,))
            assert worker.fetchone() == (int(change.id),)
            replay.execute("SET LOCAL lock_timeout = '500ms'")
            replay.execute(
                """SELECT (change_record).id, created FROM bursar.open_subscription_change(
                       %s, %s, %s, %s, %s, %s, NULL, NULL)""",
                (
                    change.subscription_id,
                    change.to_offer_id,
                    change.effective_at,
                    change.effective,
                    change.idempotency_key,
                    change.proration_behavior,
                ),
            )
            assert replay.fetchone() == (int(change.id), False)

    def test_subscription_upsert_and_read(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        state = BillingSubscriptionState(
            user_id=USER_ID,
            provider=PROVIDER,
            provider_subscription_id=SUB_ID,
            provider_customer_id=CUSTOMER_ID,
            offer_key="pro_monthly",
            plan="pro",
            status=BillingSubscriptionStatus.active,
            current_period_start="2025-01-01T00:00:00Z",
            current_period_end="2025-02-01T00:00:00Z",
            provider_updated_at="2025-01-01T00:00:00Z",
            cancel_at_period_end=False,
        )
        bs.upsert_billing_subscription(state)
        result = bs.get_billing_subscription(PROVIDER, SUB_ID)
        assert result is not None
        assert result.user_id == USER_ID
        assert result.status == BillingSubscriptionStatus.active
        assert result.plan == "pro"

    def test_subscription_not_found(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        assert bs.get_billing_subscription(PROVIDER, "nonexistent_sub") is None

    def test_subscription_update(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        bs.upsert_billing_subscription(
            BillingSubscriptionState(
                user_id=USER_ID,
                provider=PROVIDER,
                provider_subscription_id=SUB_ID,
                offer_key="pro_monthly",
                status=BillingSubscriptionStatus.active,
                provider_updated_at="2025-01-01T00:00:00Z",
                cancel_at_period_end=False,
            )
        )
        bs.upsert_billing_subscription(
            BillingSubscriptionState(
                user_id=USER_ID,
                provider=PROVIDER,
                provider_subscription_id=SUB_ID,
                status=BillingSubscriptionStatus.canceled,
                provider_updated_at="2025-01-02T00:00:00Z",
                cancel_at_period_end=False,
            )
        )
        sub = bs.get_billing_subscription(PROVIDER, SUB_ID)
        assert sub is not None
        assert sub.status == BillingSubscriptionStatus.canceled


# ── Financial read models ─────────────────────────────────────────────


class TestFinancialReadModels:
    def test_payment_tax_is_fixed_after_settlement(self, pg_database_url: str, pg_store: object) -> None:
        store, _, _ = _make_components(pg_database_url, pg_store)
        payment = BillingPaymentUpsert(
            provider=PROVIDER,
            provider_payment_id="pay_tax_basis",
            user_id=USER_ID,
            amount_minor=1000,
            tax_minor=0,
            currency="USD",
            purpose="subscription",
            status="pending",
            provider_updated_at="2026-08-19T10:00:00Z",
        )
        store.upsert_billing_payment(payment)
        settled = payment.model_copy(
            update={"status": "succeeded", "tax_minor": 100, "provider_updated_at": "2026-08-19T10:01:00Z"}
        )
        store.upsert_billing_payment(settled)
        store.upsert_billing_refund(
            BillingRefundUpsert(
                provider=PROVIDER,
                provider_refund_id="refund_gross",
                provider_payment_id=payment.provider_payment_id,
                user_id=USER_ID,
                amount_minor=1100,
                currency="USD",
                status="succeeded",
                provider_updated_at="2026-08-19T10:02:00Z",
            )
        )
        with pytest.raises(StoreError) as failure:
            store.upsert_billing_payment(
                settled.model_copy(update={"tax_minor": 0, "provider_updated_at": "2026-08-19T10:03:00Z"})
            )
        assert isinstance(failure.value.cause, psycopg2.errors.CheckViolation)
        persisted = store.get_billing_payment(PROVIDER, payment.provider_payment_id)
        assert persisted is not None and persisted.tax_minor == 100

    def test_invoice_dispute_preferences_and_customer_views_share_one_persisted_account(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        bs, _cm, service = _make_components(pg_database_url, pg_store)
        missing_user = "00000000-0000-0000-0000-000000000099"
        assert service.get_user_preferences(missing_user) is None
        assert service.list_billing_invoices(missing_user).items == []
        assert service.get_customer_by_user_id(missing_user) is None

        with pytest.raises(StoreError, match="invoice subscription is not available"):
            bs.upsert_billing_invoice(
                BillingInvoiceUpsert(
                    provider=PROVIDER,
                    provider_invoice_id="in_missing_subscription",
                    provider_subscription_id="sub_missing",
                    user_id=USER_ID,
                    status="open",
                    amount_paid_minor=0,
                    amount_due_minor=1000,
                    currency="USD",
                    provider_updated_at="2026-08-19T10:00:00Z",
                )
            )
        with pytest.raises(StoreError, match="dispute payment is required"):
            bs.upsert_billing_dispute(
                BillingDisputeUpsert(
                    provider=PROVIDER,
                    provider_dispute_id="dp_missing_payment",
                    provider_payment_id="pay_missing",
                    status="needs_response",
                    provider_updated_at="2026-08-19T10:00:00Z",
                )
            )

        bs.upsert_billing_customer(PROVIDER, "cus_financial_views", USER_ID, "billing@example.com")
        bs.upsert_billing_subscription(
            BillingSubscriptionState(
                user_id=USER_ID,
                provider=PROVIDER,
                provider_subscription_id="sub_financial_views",
                provider_customer_id="cus_financial_views",
                offer_key="pro_monthly",
                plan="pro",
                status=BillingSubscriptionStatus.active,
                provider_updated_at="2026-08-19T10:01:00Z",
                cancel_at_period_end=False,
            )
        )
        bs.upsert_billing_payment(
            BillingPaymentUpsert(
                provider=PROVIDER,
                provider_payment_id="pay_financial_views",
                provider_invoice_id="in_financial_views",
                user_id=USER_ID,
                amount_minor=1000,
                tax_minor=100,
                currency="USD",
                purpose="subscription",
                status="succeeded",
                provider_updated_at="2026-08-19T10:02:00Z",
                metadata={"reconciliation_source": "integration"},
            )
        )
        bs.upsert_billing_invoice(
            BillingInvoiceUpsert(
                provider=PROVIDER,
                provider_invoice_id="in_financial_views",
                provider_subscription_id="sub_financial_views",
                user_id=USER_ID,
                status="paid",
                amount_paid_minor=1000,
                amount_due_minor=1000,
                currency="USD",
                period_start="2026-08-01T00:00:00Z",
                period_end="2026-09-01T00:00:00Z",
                provider_updated_at="2026-08-19T10:03:00Z",
            )
        )
        bs.upsert_billing_dispute(
            BillingDisputeUpsert(
                provider=PROVIDER,
                provider_dispute_id="dp_financial_views",
                provider_payment_id="pay_financial_views",
                status="needs_response",
                reason="fraudulent",
                metadata={"case": "case-1"},
                provider_updated_at="2026-08-19T10:04:00Z",
            )
        )
        preferences = BillingPreferences(
            user_id=USER_ID,
            auto_recharge=True,
            overage_protection=True,
            email_notifications=False,
            usage_alerts=True,
            invoice_reminders=False,
        )
        service.update_user_preferences(preferences)

        customer = service.get_customer_by_user_id(USER_ID, PROVIDER)
        assert customer is not None
        assert customer.provider_customer_id == "cus_financial_views"
        invoices = service.list_billing_invoices(USER_ID).items
        assert [(invoice.provider_invoice_id, invoice.status) for invoice in invoices] == [
            ("in_financial_views", "paid")
        ]
        assert service.get_user_preferences(USER_ID) == preferences
        catalog = service.get_active_catalog_document()
        assert catalog is not None
        assert catalog["version"] == 1
        assert catalog["commerce"]["offers"]["pro_monthly"]["plan"] == "pro"
        payment = bs.get_billing_payment(PROVIDER, "pay_financial_views")
        assert payment is not None
        assert payment.metadata == {"reconciliation_source": "integration"}

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT status, reason, metadata
                FROM bursar.billing_disputes
                WHERE provider = %s AND provider_dispute_id = %s
                """,
                (PROVIDER, "dp_financial_views"),
            )
            assert cursor.fetchone() == ("needs_response", "fraudulent", {"case": "case-1"})

    def test_failed_payment_grace_recovers_through_invoice_and_dispute_events(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        bs, credits, _service = _make_components(pg_database_url, pg_store)
        service = BillingService(bs, provisioning=credits, options=BillingServiceOptions(past_due_grace_period_ms=1000))
        customer = BillingCustomerInfo(provider_customer_id="cus_recovery")
        subscription_id = "sub_recovery"
        refs = ProviderRef(product_id=PRODUCT_ID, price_id=PRICE_ID)

        created = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_recovery_subscription",
                event_type=BillingEventType.subscription_created,
                occurred_at="2026-08-19T10:00:00Z",
                account_id=USER_ID5,
                customer=customer,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription_id,
                    status=BillingSubscriptionStatus.active,
                    period_start="2026-08-01T00:00:00Z",
                    period_end="2026-09-01T00:00:00Z",
                    refs=refs,
                ),
            )
        )

        def selected() -> bool:
            with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
                _bind_tenant(cursor)
                cursor.execute(
                    """
                    SELECT entitlement_selected_at IS NOT NULL AND entitlement_deselected_at IS NULL
                    FROM bursar.billing_subscriptions WHERE provider = %s AND provider_subscription_id = %s
                    """,
                    (PROVIDER, subscription_id),
                )
                return cursor.fetchone() == (True,)

        assert created.action == "subscription_created"
        assert credits.get_user_plan(USER_ID5).plan_id is not None

        failed = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_recovery_payment_failed",
                event_type=BillingEventType.payment_failed,
                occurred_at="2026-08-19T10:01:00Z",
                customer=customer,
                subscription=BillingSubscriptionInfo(provider_subscription_id=subscription_id),
                payment=BillingPaymentInfo(
                    provider_payment_id="pay_recovery",
                    amount_minor=1000,
                    tax_minor=0,
                    currency="USD",
                    purpose="subscription",
                    status="failed",
                ),
            )
        )
        assert failed.action == "payment_failed_recorded"
        past_due = bs.get_billing_subscription(PROVIDER, subscription_id)
        assert past_due is not None
        assert past_due.status == BillingSubscriptionStatus.past_due
        assert past_due.grace_ends_at is not None
        assert credits.get_user_plan(USER_ID5).plan_id is not None
        assert selected()

        assert service.expire_past_due_grace_periods(datetime.fromisoformat("2026-08-19T10:02:00+00:00")) == 1
        assert credits.get_user_plan(USER_ID5).plan_id is None
        assert not selected()
        assert service.expire_past_due_grace_periods(datetime.fromisoformat("2026-08-19T10:02:00+00:00")) == 0

        paid = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_recovery_invoice_paid",
                event_type=BillingEventType.invoice_paid,
                occurred_at="2026-08-19T10:03:00Z",
                customer=customer,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription_id,
                    status=BillingSubscriptionStatus.active,
                    period_start="2026-08-19T10:03:00Z",
                    period_end="2026-09-19T10:03:00Z",
                    refs=refs,
                ),
                invoice=BillingInvoiceInfo(
                    provider_invoice_id="in_recovery",
                    status="paid",
                    amount_paid_minor=1000,
                    amount_due_minor=1000,
                    currency="USD",
                    period_start="2026-08-19T10:03:00Z",
                    period_end="2026-09-19T10:03:00Z",
                ),
            )
        )
        assert paid.action == "subscription_renewed"
        assert credits.get_user_plan(USER_ID5).plan_id is not None
        assert selected()
        assert [invoice.provider_invoice_id for invoice in service.list_billing_invoices(USER_ID5).items] == [
            "in_recovery"
        ]

        dispute_events = (
            (
                BillingEvent(
                    provider=PROVIDER,
                    event_id="evt_recovery_dispute_created",
                    event_type=BillingEventType.dispute_created,
                    occurred_at="2026-08-19T10:04:00Z",
                    customer=customer,
                    dispute=BillingDisputeInfo(
                        provider_dispute_id="dp_recovery",
                        provider_payment_id="pay_recovery",
                        status="needs_response",
                        reason="fraudulent",
                    ),
                ),
                "dispute_recorded",
            ),
            (
                BillingEvent(
                    provider=PROVIDER,
                    event_id="evt_recovery_dispute_closed",
                    event_type=BillingEventType.dispute_closed,
                    occurred_at="2026-08-19T10:05:00Z",
                    customer=customer,
                    dispute=BillingDisputeInfo(
                        provider_dispute_id="dp_recovery",
                        provider_payment_id="pay_recovery",
                        status="won",
                        reason="won",
                    ),
                ),
                "dispute_closed",
            ),
        )
        for dispute_event, action in dispute_events:
            result = service.ingest_billing_event(dispute_event)
            assert result.action == action

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT status, reason
                FROM bursar.billing_disputes
                WHERE provider = %s AND provider_dispute_id = %s
                """,
                (PROVIDER, "dp_recovery"),
            )
            assert cursor.fetchone() == ("won", "won")

    def test_subscription_payment_reconciles_invoice_and_async_callback(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        bs, credits, _sink = _make_components(pg_database_url, pg_store)
        callback_events: list[str] = []

        async def on_payment_succeeded(event: BillingEvent, user_id: str) -> None:
            await asyncio.sleep(0)
            callback_events.append(f"{event.event_id}:{user_id}")

        service = BillingService(
            bs,
            provisioning=credits,
            options=BillingServiceOptions(event_handlers={BillingEventType.payment_succeeded: on_payment_succeeded}),
        )
        subscription_id = "sub_payment_reconciliation"
        refs = ProviderRef(product_id=PRODUCT_ID, price_id=PRICE_ID)
        created = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_payment_reconciliation_created",
                event_type=BillingEventType.subscription_created,
                occurred_at="2026-08-19T10:00:00Z",
                account_id=USER_ID,
                customer=BillingCustomerInfo(provider_customer_id="cus_payment_reconciliation"),
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription_id,
                    status=BillingSubscriptionStatus.active,
                    period_start="2026-08-01T00:00:00Z",
                    period_end="2026-09-01T00:00:00Z",
                    refs=refs,
                ),
            )
        )
        assert created.action == "subscription_created"
        assert service.has_provisioning is True
        assert service.get_active_subscription(USER_ID) is not None
        assert service.list_cancellable_provider_subscription_ids(USER_ID) == [subscription_id]

        intent = service.create_or_get_checkout_intent(
            CheckoutIntentCreate(
                subject_id=USER_ID,
                provider=PROVIDER,
                operation_key="subscription-payment-reconciliation",
                checkout_kind="subscription",
                product_key="pro_monthly",
                request_digest="33" * 32,
                expires_at=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
            )
        )
        payment_event = BillingEvent(
            provider=PROVIDER,
            event_id="evt_payment_reconciliation_succeeded",
            event_type=BillingEventType.payment_succeeded,
            occurred_at="2026-08-19T10:01:00Z",
            subscription=BillingSubscriptionInfo(
                provider_subscription_id=subscription_id,
                period_start="2026-08-19T10:01:00Z",
                period_end="2026-09-19T10:01:00Z",
            ),
            payment=BillingPaymentInfo(
                provider_payment_id="pay_subscription_reconciliation",
                amount_minor=1000,
                tax_minor=100,
                currency="USD",
                purpose="subscription",
                status="succeeded",
            ),
            metadata={"checkout_intent_id": intent.id},
        )

        async def ingest_payment():
            return service.ingest_billing_event(payment_event)

        result = asyncio.run(ingest_payment())
        assert result.action == "payment_succeeded"
        assert callback_events == [f"evt_payment_reconciliation_succeeded:{USER_ID}"]
        payment = bs.get_billing_payment(PROVIDER, "pay_subscription_reconciliation")
        assert payment is not None
        assert payment.amount_minor == 1000
        assert payment.tax_minor == 100
        invoices = service.list_billing_invoices(USER_ID).items
        assert [(invoice.provider_invoice_id, invoice.status) for invoice in invoices] == [
            ("pay_subscription_reconciliation", "paid")
        ]
        assert invoices[0].amount_paid_minor == 1100
        assert invoices[0].amount_due_minor == 1100
        completed = service.get_checkout_intent(intent.id, USER_ID)
        assert completed is not None
        assert completed.status == "completed"

    def test_failed_subscription_event_is_durable_and_retryable(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        _bs, _credits, service = _make_components(pg_database_url, pg_store)
        service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_grace_read_created",
                event_type=BillingEventType.subscription_created,
                occurred_at="2026-08-19T10:01:00Z",
                account_id=USER_ID2,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id="sub_grace_read",
                    status=BillingSubscriptionStatus.active,
                    refs=ProviderRef(product_id=PRODUCT_ID, price_id=PRICE_ID),
                ),
            )
        )
        service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_grace_read_failed",
                event_type=BillingEventType.payment_failed,
                occurred_at="2026-08-19T10:02:00Z",
                account_id=USER_ID2,
                subscription=BillingSubscriptionInfo(provider_subscription_id="sub_grace_read"),
                payment=BillingPaymentInfo(
                    provider_payment_id="pay_grace_read",
                    amount_minor=1000,
                    tax_minor=0,
                    currency="USD",
                    purpose="subscription",
                    status="failed",
                ),
            )
        )
        assert service.get_user_subscription(USER_ID2) is not None
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                UPDATE bursar.billing_subscriptions
                SET grace_ends_at = now() - interval '1 minute'
                WHERE provider = %s AND provider_subscription_id = %s
                """,
                (PROVIDER, "sub_grace_read"),
            )
        expired = service.get_user_subscription(USER_ID2)
        assert expired is not None
        assert expired.grace_expired_at is not None
        missing_account = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_missing_account_cancellation",
                event_type=BillingEventType.subscription_canceled,
                occurred_at="2026-08-19T10:02:30Z",
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id="sub_missing_account_cancellation",
                    status=BillingSubscriptionStatus.canceled,
                ),
            )
        )
        assert missing_account.handled is False
        assert missing_account.error is not None
        event = BillingEvent(
            provider=PROVIDER,
            event_id="evt_unknown_subscription_cancellation",
            event_type=BillingEventType.subscription_canceled,
            occurred_at="2026-08-19T10:02:00Z",
            account_id=USER_ID2,
            subscription=BillingSubscriptionInfo(
                provider_subscription_id="sub_unknown_cancellation",
                status=BillingSubscriptionStatus.canceled,
            ),
        )
        first = service.ingest_billing_event(event)
        assert first.handled is False
        assert first.error is not None
        retry = service.ingest_billing_event(event)
        assert retry.handled is False
        assert retry.error is not None
        assert retry.error.startswith("billing_event_processing_failed:")

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT event.status, event.attempt_count, payload.envelope->'subscription'->>'providerSubscriptionId'
                FROM bursar.billing_events AS event
                JOIN bursar.billing_event_payloads AS payload ON payload.event_id = event.id
                WHERE event.provider = %s AND event.provider_event_id = %s
                """,
                (PROVIDER, "evt_unknown_subscription_cancellation"),
            )
            assert cursor.fetchone() == ("failed", 2, "sub_unknown_cancellation")

    def test_subscription_update_preserves_access_then_expiry_uses_terminal_plan(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        bs, credits, _sink = _make_components(pg_database_url, pg_store)
        config = deepcopy(PRICING_DICT)
        config["catalog"]["subscription_end_plan"] = "free"
        credits.catalog.publish_and_activate(config)
        service = BillingService(bs, provisioning=credits)
        subscription_id = "sub_terminal_plan_reconciliation"
        created = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_terminal_plan_created",
                event_type=BillingEventType.subscription_created,
                occurred_at="2026-08-19T10:03:00Z",
                account_id=USER_ID3,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription_id,
                    status=BillingSubscriptionStatus.active,
                    refs=ProviderRef(product_id=PRODUCT_ID, price_id=PRICE_ID),
                ),
            )
        )
        assert created.handled is True
        assert credits.get_user_plan(USER_ID3).plan_key == "pro"

        yearly = service.resolve_offer(PROVIDER, price_id="price_yearly_10000")
        assert yearly is not None
        service.create_billing_subscription_change(
            BillingSubscriptionChangeInput(
                provider=PROVIDER,
                provider_subscription_id=subscription_id,
                to_offer_id=yearly.offer_id,
                effective_at="2026-09-01T00:00:00Z",
                effective="renewal",
                idempotency_key="terminal-plan-change",
            )
        )
        assert service.get_open_billing_subscription_change(PROVIDER, subscription_id) is not None
        changed = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_terminal_plan_changed",
                event_type=BillingEventType.subscription_plan_changed,
                occurred_at="2026-08-19T10:03:30Z",
                account_id=USER_ID3,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription_id,
                    status=BillingSubscriptionStatus.active,
                    refs=ProviderRef(product_id=PRODUCT_ID, price_id="price_yearly_10000"),
                ),
            )
        )
        assert changed.action == "plan_changed"
        assert service.get_open_billing_subscription_change(PROVIDER, subscription_id) is None
        assert credits.get_user_plan(USER_ID3).plan_key == "enterprise"

        updated = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_terminal_plan_updated",
                event_type=BillingEventType.subscription_updated,
                occurred_at="2026-08-19T10:04:00Z",
                account_id=USER_ID3,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription_id,
                    status=BillingSubscriptionStatus.active,
                ),
            )
        )
        assert updated.action == "subscription_updated"
        assert credits.get_user_plan(USER_ID3).plan_key == "enterprise"

        refreshed = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_terminal_plan_refreshed",
                event_type=BillingEventType.subscription_updated,
                occurred_at="2026-08-19T10:04:30Z",
                account_id=USER_ID3,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription_id,
                    status=BillingSubscriptionStatus.active,
                    refs=ProviderRef(product_id=PRODUCT_ID, price_id="price_yearly_10000"),
                ),
            )
        )
        assert refreshed.action == "subscription_updated"

        paused = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_terminal_plan_paused",
                event_type=BillingEventType.subscription_updated,
                occurred_at="2026-08-19T10:04:45Z",
                account_id=USER_ID3,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription_id,
                    status=BillingSubscriptionStatus.paused,
                ),
            )
        )
        assert paused.action == "subscription_updated"
        assert credits.get_user_plan(USER_ID3).plan_key == "free"

        # A later manual assignment is not owned by the paused subscription;
        # terminal events must preserve that override.
        credits.set_user_plan(USER_ID3, "enterprise")

        expired = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_terminal_plan_expired",
                event_type=BillingEventType.subscription_expired,
                occurred_at="2026-08-19T10:05:00Z",
                account_id=USER_ID3,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription_id,
                    status=BillingSubscriptionStatus.expired,
                ),
            )
        )
        assert expired.action == "subscription_expired"
        assert credits.get_user_plan(USER_ID3).plan_key == "enterprise"
        stored = bs.get_billing_subscription(PROVIDER, subscription_id)
        assert stored is not None
        assert stored.status == BillingSubscriptionStatus.expired

    def test_refund_without_account_id_resolves_subject_from_persisted_payment(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        _bs, credits, service = _make_components(pg_database_url, pg_store)
        payment_id = "pay_refund_identity_fallback"
        payment = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_refund_identity_payment",
                event_type=BillingEventType.payment_succeeded,
                occurred_at="2026-08-19T11:00:00Z",
                account_id=USER_ID4,
                payment=BillingPaymentInfo(
                    provider_payment_id=payment_id,
                    amount_minor=1000,
                    tax_minor=0,
                    currency="USD",
                    refs=ProviderRef(product_id="prod_topup", price_id=PRICE_ID_TOPUP),
                    purpose="credit_topup",
                    status="succeeded",
                ),
            )
        )
        assert payment.action == "payment_succeeded"
        assert credits.get_balance(USER_ID4).balance == Decimal("1000")

        refund = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_refund_identity_fallback",
                event_type=BillingEventType.refund_created,
                occurred_at="2026-08-19T11:01:00Z",
                refund=BillingRefundInfo(
                    provider_refund_id="refund_identity_fallback",
                    provider_payment_id=payment_id,
                    amount_minor=250,
                    currency="USD",
                    status="succeeded",
                ),
            )
        )
        assert refund.action == "refund_clawback"
        assert credits.get_balance(USER_ID4).balance == Decimal("750")

    @pytest.mark.parametrize("failure_point", ["posting", "completion"])
    def test_refund_transaction_rolls_back_before_callback_and_retries(
        self, pg_database_url: str, pg_store: object, monkeypatch: pytest.MonkeyPatch, failure_point: str
    ) -> None:
        store, credits, _service = _make_components(pg_database_url, pg_store)
        callbacks: list[str] = []
        service = BillingService(
            store,
            provisioning=credits,
            options=BillingServiceOptions(
                event_handlers={BillingEventType.refund_created: lambda event, _: callbacks.append(event.event_id)}
            ),
        )
        payment = BillingEvent(
            provider=PROVIDER,
            event_id="evt_refund_tx_payment",
            event_type=BillingEventType.payment_succeeded,
            occurred_at="2026-08-19T12:00:00Z",
            account_id=USER_ID3,
            payment=BillingPaymentInfo(
                provider_payment_id="pay_refund_tx",
                amount_minor=1000,
                tax_minor=0,
                currency="USD",
                purpose="credit_topup",
                status="succeeded",
                refs=ProviderRef(price_id=PRICE_ID_TOPUP),
            ),
        )
        assert service.ingest_billing_event(payment).handled
        refund = BillingEvent(
            provider=PROVIDER,
            event_id="evt_refund_tx",
            event_type=BillingEventType.refund_created,
            occurred_at="2026-08-19T12:01:00Z",
            account_id=USER_ID3,
            refund=BillingRefundInfo(
                provider_refund_id="refund_tx",
                provider_payment_id="pay_refund_tx",
                amount_minor=500,
                currency="USD",
                status="succeeded",
            ),
        )
        original_upsert, original_complete = store.upsert_billing_refund, store.complete_billing_event
        posted_actions = []
        if failure_point == "posting":

            def fail_after_posting(input: BillingRefundUpsert) -> None:
                posted_actions.append(original_upsert(input))
                raise StoreError("refund confirmation unavailable")

            monkeypatch.setattr(store, "upsert_billing_refund", fail_after_posting)
        else:
            monkeypatch.setattr(store, "complete_billing_event", lambda *_args: False)
        assert not service.ingest_billing_event(refund).handled
        if failure_point == "posting":
            assert posted_actions == ["refund_clawback"]
        assert callbacks == []
        assert credits.get_balance(USER_ID3).balance == 1000
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute("SELECT count(*) FROM bursar.billing_refunds WHERE provider_refund_id = 'refund_tx'")
            assert cursor.fetchone() == (0,)
        monkeypatch.setattr(store, "upsert_billing_refund", original_upsert)
        monkeypatch.setattr(store, "complete_billing_event", original_complete)
        assert service.ingest_billing_event(refund).handled
        assert callbacks == ["evt_refund_tx"]
        assert credits.get_balance(USER_ID3).balance == 500

    def test_successful_payment_with_paid_invoice_is_not_classified_as_failure(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        store, _credits, service = _make_components(pg_database_url, pg_store)
        subscription = BillingSubscriptionInfo(
            provider_subscription_id="sub_payment_invoice",
            status=BillingSubscriptionStatus.active,
            refs=ProviderRef(price_id=PRICE_ID),
        )
        invoice = BillingInvoiceInfo(
            provider_invoice_id="in_payment_invoice",
            status="paid",
            amount_paid_minor=1000,
            amount_due_minor=1000,
            currency="USD",
        )
        paid = BillingEvent(
            provider=PROVIDER,
            event_id="evt_paid_invoice",
            event_type=BillingEventType.invoice_paid,
            occurred_at="2026-08-19T12:00:00Z",
            account_id=USER_ID3,
            subscription=subscription,
            invoice=invoice,
        )
        assert service.ingest_billing_event(paid).handled
        payment = paid.model_copy(
            update={
                "event_id": "evt_paid_invoice_payment",
                "event_type": BillingEventType.payment_succeeded,
                "occurred_at": "2026-08-19T12:01:00Z",
                "payment": BillingPaymentInfo(
                    provider_payment_id="pi_paid_invoice",
                    amount_minor=1000,
                    tax_minor=0,
                    currency="USD",
                    purpose="subscription",
                    status="succeeded",
                ),
            }
        )
        assert service.ingest_billing_event(payment).action == "payment_succeeded"
        saved_payment = store.get_billing_payment(PROVIDER, "pi_paid_invoice")
        assert saved_payment is not None and saved_payment.status == "succeeded"

    def test_dodo_settled_payment_preserves_legacy_metadata(self, pg_database_url: str, pg_store: object) -> None:
        store, credits, service = _make_components(pg_database_url, pg_store)
        config = deepcopy(PRICING_DICT)
        config["commerce"]["offers"]["standard_topup"]["providers"]["dodo"] = {
            "type": "dodo_product",
            "product_id": "dodo_legacy_pack",
        }
        credits.catalog.publish_and_activate(config)
        event = BillingEvent(
            provider="dodo",
            event_id="dodo_legacy_first",
            event_type=BillingEventType.payment_succeeded,
            occurred_at="2026-08-19T12:00:00Z",
            account_id=USER_ID3,
            metadata={"merchant_note": "original"},
            payment=BillingPaymentInfo(
                provider_payment_id="pay_dodo_legacy",
                amount_minor=1000,
                tax_minor=0,
                currency="USD",
                purpose="credit_topup",
                status="succeeded",
                refs=ProviderRef(product_id="dodo_legacy_pack"),
            ),
        )
        assert service.ingest_billing_event(event).handled
        existing = store.get_billing_payment("dodo", "pay_dodo_legacy")
        assert existing is not None
        legacy = {**existing.metadata, "merchant_note": "original"}
        legacy["credits_per_unit"] = str(legacy["credits_per_unit"]) + ".000"
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                "UPDATE bursar.billing_payments SET metadata = %s WHERE id = %s", (Json(legacy), existing.id)
            )
        retry = event.model_copy(update={"event_id": "dodo_legacy_second"})
        assert service.ingest_billing_event(retry).handled
        saved_payment = store.get_billing_payment("dodo", "pay_dodo_legacy")
        assert saved_payment is not None and saved_payment.metadata == legacy
        assert credits.get_balance(USER_ID3).balance == Decimal("1000")
        assert event.payment is not None
        changed = event.model_copy(
            update={
                "event_id": "dodo_legacy_changed",
                "payment": event.payment.model_copy(update={"amount_minor": 2000}),
            }
        )
        assert not service.ingest_billing_event(changed).handled
        conflicting = retry.model_copy(update={"metadata": {"merchant_note": "changed"}})
        assert not service.ingest_billing_event(conflicting).handled

    def test_lookup_key_resolves_custom_subscription(self, pg_database_url: str, pg_store: object) -> None:
        store, credits, service = _make_components(pg_database_url, pg_store)
        config = deepcopy(PRICING_DICT)
        config["commerce"]["providers"]["vendor"] = {"type": "custom", "adapter": "vendor"}
        config["commerce"]["offers"]["pro_monthly"]["providers"]["vendor"] = {
            "type": "custom_object",
            "object_kind": "subscription",
            "external_id": {"test": "plan_external"},
        }
        credits.catalog.publish_and_activate(config)
        assert store.resolve_billing_offer_by_lookup("vendor", "plan_external") is not None
        result = service.ingest_billing_event(
            BillingEvent(
                provider="vendor",
                event_id="evt_lookup_subscription",
                event_type=BillingEventType.subscription_created,
                occurred_at="2026-08-19T12:00:00Z",
                account_id=USER_ID3,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id="sub_lookup",
                    status=BillingSubscriptionStatus.active,
                    refs=ProviderRef(lookup_key="plan_external"),
                ),
            )
        )
        assert result.handled
        saved_subscription = store.get_billing_subscription("vendor", "sub_lookup")
        assert saved_subscription is not None and saved_subscription.offer_key == "pro_monthly"

    def test_lookup_key_topup_retry_keeps_claimed_catalog_terms(
        self, pg_database_url: str, pg_store: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store, credits, service = _make_components(pg_database_url, pg_store)
        config = deepcopy(PRICING_DICT)
        config["commerce"]["providers"]["vendor"] = {"type": "custom", "adapter": "vendor"}
        config["commerce"]["offers"]["standard_topup"]["providers"]["vendor"] = {
            "type": "custom_object",
            "object_kind": "one_time",
            "external_id": {"test": "pack_external"},
        }
        credits.catalog.publish_and_activate(config)
        assert store.resolve_credit_topup_by_lookup("vendor", "pack_external") is not None
        event = BillingEvent(
            provider="vendor",
            event_id="evt_lookup_topup",
            event_type=BillingEventType.payment_succeeded,
            occurred_at="2026-08-19T12:00:00Z",
            account_id=USER_ID3,
            payment=BillingPaymentInfo(
                provider_payment_id="pay_lookup_topup",
                amount_minor=1000,
                tax_minor=0,
                currency="USD",
                purpose="credit_topup",
                status="succeeded",
                refs=ProviderRef(lookup_key="pack_external"),
            ),
        )
        grant = store.grant_billing_credit

        def fail_grant(_grant: BillingCreditGrantCreate) -> None:
            raise StoreError("temporary grant failure")

        monkeypatch.setattr(store, "grant_billing_credit", fail_grant)
        first = service.ingest_billing_event(event)
        assert not first.handled
        assert first.error == "billing_event_processing_failed:STORE_ERROR"
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                "SELECT resolved_topup_id FROM bursar.billing_events WHERE provider_event_id = %s", (event.event_id,)
            )
            row = cursor.fetchone()
            assert row is not None and row[0] is not None
        config["commerce"]["offers"]["standard_topup"]["credits_per_unit"] = "2000"
        credits.catalog.publish_and_activate(config)
        monkeypatch.setattr(store, "grant_billing_credit", grant)
        assert service.ingest_billing_event(event).handled
        assert credits.get_balance(USER_ID3).balance == Decimal("1000")
        assert service.ingest_billing_event(event).action == "duplicate"
        assert credits.get_balance(USER_ID3).balance == Decimal("1000")

    def test_topup_transaction_rolls_back_and_retries(
        self, pg_database_url: str, pg_store: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store, credits, service = _make_components(pg_database_url, pg_store)
        event = BillingEvent(
            provider=PROVIDER,
            event_id="evt_topup_rollback",
            event_type=BillingEventType.payment_succeeded,
            occurred_at="2026-08-19T12:00:00Z",
            account_id=USER_ID3,
            payment=BillingPaymentInfo(
                provider_payment_id="pay_topup_rollback",
                amount_minor=1000,
                tax_minor=0,
                currency="USD",
                purpose="credit_topup",
                status="succeeded",
                refs=ProviderRef(price_id=PRICE_ID_TOPUP),
            ),
        )
        grant = store.grant_billing_credit

        def fail_grant(_grant: BillingCreditGrantCreate) -> None:
            raise StoreError("grant unavailable")

        monkeypatch.setattr(store, "grant_billing_credit", fail_grant)
        assert not service.ingest_billing_event(event).handled
        assert store.get_billing_payment(PROVIDER, "pay_topup_rollback") is None
        assert credits.get_balance(USER_ID3).balance == 0
        monkeypatch.setattr(store, "grant_billing_credit", grant)
        assert service.ingest_billing_event(event).handled
        assert credits.get_balance(USER_ID3).balance == 1000

    def test_invoice_documents_and_failed_receipt_ordering(self, pg_database_url: str, pg_store: object) -> None:
        store, _credits, service = _make_components(pg_database_url, pg_store)
        subscription = BillingSubscriptionInfo(
            provider_subscription_id="sub_invoice_order",
            status=BillingSubscriptionStatus.active,
            refs=ProviderRef(price_id=PRICE_ID),
        )
        invoice = BillingInvoiceInfo(
            provider_invoice_id="in_invoice_order",
            status="draft",
            amount_paid_minor=0,
            amount_due_minor=1000,
            currency="USD",
        )
        created = BillingEvent(
            provider=PROVIDER,
            event_id="evt_invoice_order_created",
            event_type=BillingEventType.invoice_created,
            occurred_at="2026-08-19T12:00:00Z",
            account_id=USER_ID3,
            invoice=invoice,
        )
        assert service.ingest_billing_event(created).action == "invoice_created"
        paid = created.model_copy(
            update={
                "event_id": "evt_invoice_order_paid",
                "event_type": BillingEventType.invoice_paid,
                "occurred_at": "2026-08-19T12:01:00Z",
                "subscription": subscription,
                "invoice": invoice.model_copy(update={"status": "paid", "amount_paid_minor": 1000}),
            }
        )
        assert service.ingest_billing_event(paid).handled
        failed = paid.model_copy(
            update={
                "event_id": "evt_invoice_order_failed",
                "event_type": BillingEventType.invoice_payment_failed,
                "occurred_at": "2026-08-19T12:02:00Z",
                "invoice": invoice.model_copy(update={"status": "open"}),
            }
        )
        assert service.ingest_billing_event(failed).action == "stale_payment_event"
        saved_subscription = store.get_billing_subscription(PROVIDER, "sub_invoice_order")
        assert saved_subscription is not None and saved_subscription.status == "active"
        store.upsert_billing_subscription(
            BillingSubscriptionState(
                user_id=USER_ID3,
                provider=PROVIDER,
                provider_subscription_id="sub_invoice_other",
                offer_key="pro_monthly",
                status=BillingSubscriptionStatus.canceled,
                cancel_at_period_end=True,
                provider_updated_at="2026-08-19T12:02:00Z",
            )
        )
        with pytest.raises(StoreError):
            store.upsert_billing_invoice(
                BillingInvoiceUpsert(
                    provider=PROVIDER,
                    provider_invoice_id="in_invoice_order",
                    provider_subscription_id="sub_invoice_other",
                    user_id=USER_ID3,
                    status="paid",
                    amount_paid_minor=1000,
                    amount_due_minor=1000,
                    currency="USD",
                    provider_updated_at="2026-08-19T12:03:00Z",
                )
            )

    def test_concurrent_invoice_identity_enrichment_accepts_only_one_subscription(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        store, _credits, service = _make_components(pg_database_url, pg_store)
        for suffix in ("a", "b"):
            store.upsert_billing_subscription(
                BillingSubscriptionState(
                    user_id=USER_ID3,
                    provider=PROVIDER,
                    provider_subscription_id=f"sub_invoice_race_{suffix}",
                    offer_key="pro_monthly",
                    status=BillingSubscriptionStatus.canceled,
                    cancel_at_period_end=True,
                    provider_updated_at="2026-08-19T12:00:00Z",
                )
            )
        invoice = BillingInvoiceUpsert(
            provider=PROVIDER,
            provider_invoice_id="in_identity_race",
            user_id=USER_ID3,
            status="draft",
            amount_paid_minor=0,
            amount_due_minor=1000,
            currency="USD",
            provider_updated_at="2026-08-19T12:00:00Z",
        )
        store.upsert_billing_invoice(invoice)
        barrier = Barrier(2)

        def update(suffix: str) -> bool:
            barrier.wait(timeout=10)
            try:
                store.upsert_billing_invoice(
                    invoice.model_copy(
                        update={
                            "provider_subscription_id": f"sub_invoice_race_{suffix}",
                            "provider_updated_at": "2026-08-19T12:01:00Z",
                        }
                    )
                )
                return True
            except StoreError:
                return False

        with ThreadPoolExecutor(max_workers=2) as executor:
            assert sorted(executor.map(update, ("a", "b"))) == [False, True]
        assert service.list_billing_invoices(USER_ID3).items[0].provider_invoice_id == "in_identity_race"

    def test_concurrent_payment_success_does_not_lose_to_delayed_failure(
        self, pg_database_url: str, pg_store: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store, _credits, service = _make_components(pg_database_url, pg_store)
        subscription = BillingSubscriptionInfo(
            provider_subscription_id="sub_concurrent_failure",
            status=BillingSubscriptionStatus.active,
            refs=ProviderRef(price_id=PRICE_ID),
        )
        payment = BillingPaymentInfo(
            provider_payment_id="pay_concurrent_failure",
            amount_minor=1000,
            tax_minor=0,
            currency="USD",
            purpose="subscription",
            status="failed",
        )
        failed = BillingEvent(
            provider=PROVIDER,
            event_id="evt_concurrent_failure",
            event_type=BillingEventType.payment_failed,
            occurred_at="2026-08-19T12:04:00Z",
            account_id=USER_ID3,
            payment=payment,
            subscription=subscription,
        )
        succeeded = failed.model_copy(
            update={
                "event_id": "evt_concurrent_success",
                "event_type": BillingEventType.payment_succeeded,
                "occurred_at": "2026-08-19T12:03:00Z",
                "payment": payment.model_copy(update={"status": "succeeded"}),
            }
        )
        assert service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_concurrent_initial",
                event_type=BillingEventType.subscription_created,
                occurred_at="2026-08-19T12:00:00Z",
                account_id=USER_ID3,
                subscription=subscription,
            )
        ).handled
        read = store.get_billing_payment
        ready, release, success_started = Event(), Event(), Event()
        upsert = store.upsert_billing_payment

        def observe_upsert(input: BillingPaymentUpsert):
            if input.status == "succeeded":
                success_started.set()
            return upsert(input)

        def pause_failure(provider: str, payment_id: str):
            result = read(provider, payment_id)
            if result and result.status == "failed":
                ready.set()
                assert release.wait(10)
            return result

        monkeypatch.setattr(store, "get_billing_payment", pause_failure)
        monkeypatch.setattr(store, "upsert_billing_payment", observe_upsert)
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(service.ingest_billing_event, failed)
            try:
                assert ready.wait(10)
                second = executor.submit(service.ingest_billing_event, succeeded)
                assert success_started.wait(10)
                assert not second.done()
            finally:
                release.set()
            assert first.result(timeout=10).handled
            assert second.result(timeout=10).handled
        saved_subscription = store.get_billing_subscription(PROVIDER, "sub_concurrent_failure")
        assert saved_subscription is not None and saved_subscription.status == "active"

    def test_late_failed_payment_does_not_downgrade_settled_subscription(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        store, _credits, service = _make_components(pg_database_url, pg_store)
        subscription = BillingSubscriptionInfo(
            provider_subscription_id="sub_ordered_failure",
            status=BillingSubscriptionStatus.active,
            refs=ProviderRef(price_id=PRICE_ID),
        )
        payment = BillingPaymentInfo(
            provider_payment_id="pay_ordered_failure",
            amount_minor=1000,
            tax_minor=0,
            currency="USD",
            purpose="subscription",
            status="succeeded",
        )
        event = BillingEvent(
            provider=PROVIDER,
            event_id="evt_ordered_success",
            event_type=BillingEventType.payment_succeeded,
            occurred_at="2026-08-19T12:03:00Z",
            account_id=USER_ID3,
            payment=payment,
            subscription=subscription,
        )
        assert service.ingest_billing_event(event).handled
        failed = service.ingest_billing_event(
            event.model_copy(
                update={
                    "event_id": "evt_ordered_failure",
                    "event_type": BillingEventType.payment_failed,
                    "occurred_at": "2026-08-19T12:04:00Z",
                    "payment": payment.model_copy(update={"status": "failed"}),
                }
            )
        )
        assert failed.action == "stale_payment_event"
        saved_subscription = store.get_billing_subscription(PROVIDER, "sub_ordered_failure")
        assert saved_subscription is not None and saved_subscription.status == "active"

    def test_topup_wrong_currency_must_not_grant_credits(self, pg_database_url: str, pg_store: object) -> None:
        _store, credits, service = _make_components(pg_database_url, pg_store)
        assert (
            _store.resolve_credit_topup(
                PROVIDER, price_id=PRICE_ID_TOPUP, subject_id=USER_ID3, provider_payment_id="pay_wrong_currency"
            )
            is not None
        )
        result = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_topup_wrong_currency",
                event_type=BillingEventType.payment_succeeded,
                occurred_at="2026-08-19T12:03:00Z",
                account_id=USER_ID3,
                payment=BillingPaymentInfo(
                    provider_payment_id="pay_wrong_currency",
                    amount_minor=1000,
                    tax_minor=0,
                    currency="EUR",
                    refs=ProviderRef(price_id=PRICE_ID_TOPUP),
                    purpose="credit_topup",
                    status="succeeded",
                ),
            )
        )
        assert not result.handled
        assert result.error == "topup_currency_mismatch"
        assert credits.get_balance(USER_ID3).balance == Decimal("0")

    def test_checkout_webhooks_close_intents_and_reject_underpaid_topups(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        _bs, credits, service = _make_components(pg_database_url, pg_store)

        def create_intent(operation_key: str) -> str:
            return service.create_or_get_checkout_intent(
                CheckoutIntentCreate(
                    subject_id=USER_ID3,
                    provider=PROVIDER,
                    operation_key=operation_key,
                    checkout_kind="credit_topup",
                    product_key="standard_topup",
                    request_digest="44" * 32,
                    expires_at=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
                )
            ).id

        expired_id = create_intent("checkout-webhook-expired")
        expired = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_checkout_webhook_expired",
                event_type=BillingEventType.checkout_expired,
                occurred_at="2026-08-19T12:00:00Z",
                account_id=USER_ID3,
                metadata={"checkout_intent_id": expired_id},
            )
        )
        assert expired.action == "ignored"
        expired_intent = service.get_checkout_intent(expired_id, USER_ID3)
        assert expired_intent is not None
        assert expired_intent.status == "expired"

        completed_id = create_intent("checkout-webhook-completed")
        completed = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_checkout_webhook_completed",
                event_type=BillingEventType.checkout_completed,
                occurred_at="2026-08-19T12:01:00Z",
                account_id=USER_ID3,
                customer=BillingCustomerInfo(
                    provider_customer_id="cus_checkout_webhook",
                    email="checkout@example.com",
                ),
                metadata={"checkout_intent_id": completed_id},
            )
        )
        assert completed.action == "checkout_completed"
        completed_intent = service.get_checkout_intent(completed_id, USER_ID3)
        assert completed_intent is not None
        assert completed_intent.status == "completed"
        assert service.get_customer_by_user_id(USER_ID3, PROVIDER) is not None

        failed_id = create_intent("checkout-webhook-payment-failed")
        failed = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_checkout_webhook_payment_failed",
                event_type=BillingEventType.payment_failed,
                occurred_at="2026-08-19T12:02:00Z",
                account_id=USER_ID3,
                payment=BillingPaymentInfo(
                    provider_payment_id="pay_checkout_webhook_failed",
                    amount_minor=1000,
                    tax_minor=0,
                    currency="USD",
                    purpose="credit_topup",
                    status="failed",
                ),
                metadata={"checkout_intent_id": failed_id},
            )
        )
        assert failed.action == "payment_failed_recorded"
        failed_intent = service.get_checkout_intent(failed_id, USER_ID3)
        assert failed_intent is not None
        assert failed_intent.status == "failed"

        underpaid = service.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_checkout_webhook_underpaid",
                event_type=BillingEventType.payment_succeeded,
                occurred_at="2026-08-19T12:03:00Z",
                account_id=USER_ID3,
                payment=BillingPaymentInfo(
                    provider_payment_id="pay_checkout_webhook_underpaid",
                    amount_minor=999,
                    tax_minor=0,
                    currency="USD",
                    refs=ProviderRef(price_id=PRICE_ID_TOPUP),
                    purpose="credit_topup",
                    status="succeeded",
                ),
            )
        )
        assert underpaid.error == "topup_amount_out_of_bounds"
        assert not underpaid.handled
        assert credits.get_balance(USER_ID3).balance == Decimal("0")

    def test_pseudonymized_financial_subject_cannot_reintroduce_mutable_identity(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        store, _credits, service = _make_components(pg_database_url, pg_store)
        store.upsert_billing_customer(PROVIDER, "cus_pseudonymized", USER_ID4, "pii@example.com")
        payment = BillingPaymentUpsert(
            provider=PROVIDER,
            provider_payment_id="pay_pseudonymized",
            user_id=USER_ID4,
            amount_minor=1000,
            tax_minor=0,
            currency="USD",
            purpose="subscription",
            status="succeeded",
            provider_updated_at="2026-08-19T13:00:00Z",
            metadata={"email": "pii@example.com"},
        )
        store.upsert_billing_payment(payment)

        service.pseudonymize_financial_subject(USER_ID4)
        store.upsert_billing_customer(
            PROVIDER,
            "cus_pseudonymized",
            USER_ID4,
            "reintroduced@example.com",
        )
        store.upsert_billing_payment(
            payment.model_copy(
                update={
                    "provider_updated_at": "2026-08-19T13:00:01Z",
                    "metadata": {"email": "reintroduced@example.com"},
                }
            )
        )

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT
                    subject.pseudonymized_at IS NOT NULL,
                    customer.email,
                    customer.metadata,
                    payment.metadata
                FROM bursar.subjects AS subject
                JOIN bursar.billing_customers AS customer ON customer.subject_id = subject.id
                JOIN bursar.billing_payments AS payment ON payment.subject_id = subject.id
                WHERE subject.id = %s::uuid
                """,
                (USER_ID4,),
            )
            assert cursor.fetchone() == (True, None, {}, {})

    def test_duplicate_active_subscription_is_recorded_without_replacing_entitlement(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        _store, credits, service = _make_components(pg_database_url, pg_store)
        customer = BillingCustomerInfo(provider_customer_id="cus_subscription_conflict")

        def subscription_event(event_id: str, subscription_id: str) -> BillingEvent:
            return BillingEvent(
                provider=PROVIDER,
                event_id=event_id,
                event_type=BillingEventType.subscription_created,
                occurred_at="2026-08-19T14:00:00Z",
                account_id=USER_ID2,
                customer=customer,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription_id,
                    status=BillingSubscriptionStatus.active,
                    refs=ProviderRef(price_id=PRICE_ID),
                ),
            )

        first = service.ingest_billing_event(
            subscription_event("evt_subscription_conflict_original", "sub_conflict_original")
        )
        duplicate = service.ingest_billing_event(
            subscription_event("evt_subscription_conflict_duplicate", "sub_conflict_duplicate")
        )

        assert first.action == "subscription_created"
        assert duplicate.handled is False
        assert duplicate.error == "subscription_conflict"
        assert credits.get_user_plan(USER_ID2).plan_key == "pro"
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT
                    conflict.duplicate_provider_subscription_id,
                    subscription.provider_subscription_id,
                    event.provider_event_id
                FROM bursar.billing_subscription_conflicts AS conflict
                JOIN bursar.billing_subscriptions AS subscription
                  ON subscription.id = conflict.existing_subscription_id
                JOIN bursar.billing_events AS event
                  ON event.id = conflict.billing_event_id
                WHERE event.provider_event_id = %s
                """,
                ("evt_subscription_conflict_duplicate",),
            )
            assert cursor.fetchone() == (
                "sub_conflict_duplicate",
                "sub_conflict_original",
                "evt_subscription_conflict_duplicate",
            )


# ── Event idempotency ──────────────────────────────────────────────────


class TestEventIdempotency:
    def test_dodo_precise_identity_aliases_claims_without_rewriting_archive(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        prefix = "dodo:payment.succeeded:pay_alias:2026-12-01T00:00:00"
        py_id, go_id = prefix + "+00:00", prefix + ".000Z"

        def envelope(event_id: str) -> dict:
            return {
                "provider": "dodo",
                "eventId": event_id,
                "eventType": "payment.succeeded",
                "payment": {"providerPaymentId": "pay_alias", "amountMinor": 100},
                "__bursarDodoIdentity": 3,
            }

        first = bs.claim_billing_event("dodo", py_id, "payment.succeeded", envelope(py_id))
        assert first.status == "claimed" and first.claim_token
        assert bs.claim_billing_event("dodo", go_id, "payment.succeeded", envelope(go_id)).status == "busy"
        assert bs.fail_billing_event("dodo", go_id, first.claim_token, "retry")
        reclaimed = bs.claim_billing_event("dodo", go_id, "payment.succeeded", envelope(go_id))
        assert reclaimed.status == "claimed" and reclaimed.claim_token
        assert bs.complete_billing_event("dodo", py_id, reclaimed.claim_token)
        assert bs.claim_billing_event("dodo", py_id, "payment.succeeded", envelope(py_id)).status == "duplicate"
        exact_unmarked = envelope(py_id)
        exact_unmarked.pop("__bursarDodoIdentity")
        assert bs.claim_billing_event("dodo", py_id, "payment.succeeded", exact_unmarked).status == "duplicate"
        changed = envelope(go_id)
        changed["payment"]["amountMinor"] = 101
        assert bs.claim_billing_event("dodo", go_id, "payment.succeeded", changed).status == "idempotency_conflict"
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                "SELECT envelope FROM bursar.billing_event_payloads WHERE event_id = %s", (first.billing_event_id,)
            )
            row = cursor.fetchone()
            assert row is not None
            archived = row[0]
            assert archived["eventId"] == py_id and "__bursarDodoIdentity" not in archived
            cursor.execute("DELETE FROM bursar.billing_event_payloads WHERE event_id = %s", (first.billing_event_id,))
        assert bs.claim_billing_event("dodo", go_id, "payment.succeeded", envelope(go_id)).status == "duplicate"
        assert bs.claim_billing_event("dodo", go_id, "payment.succeeded", changed).status == "idempotency_conflict"
        distinct_id = prefix + ".000001Z"
        assert (
            bs.claim_billing_event("dodo", distinct_id, "payment.succeeded", envelope(distinct_id)).status == "claimed"
        )

        concurrent_prefix = "dodo:payment.succeeded:pay_concurrent:2026-12-01T00:00:00.123"
        concurrent_ids = (concurrent_prefix + "Z", concurrent_prefix + "000+00:00")
        start = Barrier(2)

        def concurrent_claim(event_id: str):
            with PostgresBillingStore(pg_database_url, tenant_id=TEST_TENANT_ID, provider_environment="test") as worker:
                request = {
                    "provider": "dodo",
                    "eventId": event_id,
                    "eventType": "payment.succeeded",
                    "payment": {"providerPaymentId": "pay_concurrent", "amountMinor": 100},
                    "__bursarDodoIdentity": 3,
                }
                start.wait(timeout=10)
                return worker.claim_billing_event("dodo", event_id, "payment.succeeded", request)

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(concurrent_claim, concurrent_ids))
        assert sorted(result.status for result in results) == ["busy", "claimed"]
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                "SELECT count(*) FROM bursar.billing_events WHERE provider_event_id = ANY(%s)", (list(concurrent_ids),)
            )
            assert cursor.fetchone() == (1,)

        legacy_id = "dodo:payment.succeeded:pay_legacy:2026-12-01T00:00:00.123Z"
        legacy_envelope = {
            "provider": "dodo",
            "eventId": legacy_id,
            "eventType": "payment.succeeded",
            "payment": {"providerPaymentId": "pay_legacy", "amountMinor": 100},
        }
        legacy = bs.claim_billing_event("dodo", legacy_id, "payment.succeeded", legacy_envelope)
        assert legacy.status == "claimed" and legacy.claim_token
        assert bs.complete_billing_event("dodo", legacy_id, legacy.claim_token)
        assert bs.claim_billing_event("dodo", legacy_id, "payment.succeeded", legacy_envelope).status == "duplicate"
        precise_id = "dodo:payment.succeeded:pay_legacy:2026-12-01T00:00:00.123400+00:00"
        precise_envelope = {**legacy_envelope, "eventId": precise_id, "__bursarDodoIdentity": 3}
        assert (
            bs.claim_billing_event("dodo", precise_id, "payment.succeeded", precise_envelope).status
            == "idempotency_conflict"
        )
        duplicate_prefix = "dodo:payment.succeeded:pay_twice:2026-12-01T00:00:00.456789"
        first_id, old_id = duplicate_prefix + "Z", duplicate_prefix + "+00:00"
        initial_envelope = {
            "provider": "dodo",
            "eventId": first_id,
            "eventType": "payment.succeeded",
            "payment": {"providerPaymentId": "pay_twice", "amountMinor": 100},
        }
        assert bs.claim_billing_event("dodo", first_id, "payment.succeeded", initial_envelope).status == "claimed"
        old_envelope = {
            **initial_envelope,
            "eventId": old_id,
            "payment": {"providerPaymentId": "pay_twice", "amountMinor": 101},
        }
        # Seed a second pre-existing receipt, which current claims now fence.
        seed_id = old_id.replace("pay_twice", "pay_seed")
        seed_envelope = {**old_envelope, "eventId": seed_id}
        seed = bs.claim_billing_event("dodo", seed_id, "payment.succeeded", seed_envelope)
        assert seed.status == "claimed"
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """UPDATE bursar.billing_events SET provider_event_id = %s,
                   envelope_digest = pg_catalog.sha256(convert_to(
                       bursar.canonical_billing_event_envelope(%s::jsonb)::text, 'UTF8'))
                   WHERE id = %s""",
                (old_id, Json(old_envelope), seed.billing_event_id),
            )
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """UPDATE bursar.billing_events
                   SET dodo_precise_identity = bursar.dodo_precise_identity(provider_event_id),
                   dodo_identity_version = 1 WHERE provider_event_id = %s""",
                (duplicate_prefix + "Z",),
            )
        marked = {**old_envelope, "__bursarDodoIdentity": 3}
        assert bs.claim_billing_event("dodo", old_id, "payment.succeeded", marked).status == "busy"
        mismatched = {**marked, "payment": {"providerPaymentId": "pay_twice", "amountMinor": 100}}
        assert bs.claim_billing_event("dodo", old_id, "payment.succeeded", mismatched).status == "idempotency_conflict"

        for resource, old_suffix, new_suffix in (
            ("pay_old_z", "Z", "+00:00"),
            ("pay_old_offset", "+00:00", "Z"),
            ("pay_old_pruned", "Z", "+00:00"),
        ):
            old_id = f"dodo:payment.succeeded:{resource}:2026-12-01T00:00:00.123400{old_suffix}"
            new_id = f"dodo:payment.succeeded:{resource}:2026-12-01T00:00:00.123400{new_suffix}"
            old = {
                "provider": "dodo",
                "eventId": old_id,
                "eventType": "payment.succeeded",
                "payment": {"providerPaymentId": resource, "amountMinor": 100},
            }
            new = {**old, "eventId": new_id, "__bursarDodoIdentity": 3}
            previous = bs.claim_billing_event("dodo", old_id, "payment.succeeded", old)
            assert previous.status == "claimed" and previous.claim_token
            assert bs.complete_billing_event("dodo", old_id, previous.claim_token)
            if resource == "pay_old_pruned":
                with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
                    _bind_tenant(cursor)
                    cursor.execute(
                        "DELETE FROM bursar.billing_event_payloads WHERE event_id = %s",
                        (previous.billing_event_id,),
                    )
            assert bs.claim_billing_event("dodo", old_id, "payment.succeeded", old).status == "duplicate"
            assert bs.claim_billing_event("dodo", new_id, "payment.succeeded", new).status == "idempotency_conflict"
            changed = {**new, "payment": {"providerPaymentId": resource, "amountMinor": 101}}
            assert bs.claim_billing_event("dodo", new_id, "payment.succeeded", changed).status == "idempotency_conflict"

    def test_dodo_exact_submicrosecond_ids_keep_distinct_instants_and_fence_legacy(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)

        def claim(resource: str, instant: str, *, version: int | None = 2, amount: int = 100):
            key = f"dodo:payment.succeeded:{resource}:{instant}"
            value = {
                "provider": "dodo",
                "eventId": key,
                "eventType": "payment.succeeded",
                "payment": {"providerPaymentId": resource, "amountMinor": amount},
            }
            if version is not None:
                value["__bursarDodoIdentity"] = version
            return bs.claim_billing_event("dodo", key, "payment.succeeded", value)

        first = claim("same_micro", "2026-12-01T00:00:00.12345671Z")
        second = claim("same_micro", "2026-12-01T00:00:00.12345672Z")
        assert first.status == second.status == "claimed"
        assert first.billing_event_id != second.billing_event_id
        assert claim("same_micro", "2026-12-01T00:00:00.1234567100+00:00").status == "busy"
        assert claim("same_micro", "2026-12-01T00:00:00.1234567100+00:00", amount=101).status == "idempotency_conflict"
        assert claim("same_micro", "2026-12-01T00:00:00.123456Z", version=None).status == "idempotency_conflict"
        assert claim("same_micro", "2026-12-01T00:00:00.123Z", version=None).status == "idempotency_conflict"
        # A new, verified microsecond instant is distinct from both finer events.
        assert claim("same_micro", "2026-12-01T00:00:00.123456Z", version=3).status == "claimed"
        assert claim("rollover", "2026-12-01T00:00:00.9999999Z").status == "claimed"
        assert claim("rollover", "2026-12-01T00:00:01.000Z", version=None).status == "idempotency_conflict"
        assert claim("rollover", "2026-12-01T00:00:01.0000001Z").status == "claimed"
        assert claim("midnight_v1", "2026-12-01T23:59:59.999999993Z").status == "claimed"
        assert claim("midnight_v1", "2026-12-01T23:59:59.999999+00:00", version=1).status == "idempotency_conflict"
        assert claim("midnight_v1", "2026-12-01T23:59:59.999999993Z").status == "busy"
        assert claim("midnight_v1_reverse", "2026-12-01T23:59:59.999999+00:00", version=1).status == "claimed"
        assert claim("midnight_v1_reverse", "2026-12-01T23:59:59.999999993Z").status == "idempotency_conflict"
        assert claim("midnight_v1_reverse", "2026-12-01T23:59:59.999999+00:00", version=1).status == "busy"
        assert claim("beyond_nanos", "2026-12-01T00:00:00.123456789123Z").status == "claimed"
        assert claim("beyond_nanos", "2026-12-01T00:00:00.123456789124Z").status == "claimed"
        assert claim("pay.with:colon", "2026-12-01T00:00:00.12345671Z").status == "claimed"
        assert claim("pay.with:colon", "2026-12-01T00:00:00.123456710+00:00").status == "busy"

        # Both a truncated Python ID and rounded Go/JS ID could describe the
        # submicrosecond source; neither may be silently treated as new.
        assert claim("legacy_floor", "2026-12-01T00:00:00.123456+00:00", version=None).status == "claimed"
        assert claim("legacy_floor", "2026-12-01T00:00:00.12345671Z").status == "idempotency_conflict"
        assert claim("legacy_ceil", "2026-12-01T00:00:00.123457Z", version=None).status == "claimed"
        assert claim("legacy_ceil", "2026-12-01T00:00:00.12345671Z").status == "idempotency_conflict"
        assert claim("legacy_carry", "2026-12-01T00:00:01.000Z", version=None).status == "claimed"
        assert claim("legacy_carry", "2026-12-01T00:00:00.9999999Z").status == "idempotency_conflict"
        # Old v1 markers may have been made after SDK timestamp truncation.
        assert claim("legacy_marker", "2026-12-01T00:00:00.123456Z", version=1).status == "claimed"
        assert claim("legacy_marker", "2026-12-01T00:00:00.12345671Z").status == "idempotency_conflict"
        assert claim("old_to_old", "2026-12-01T00:00:00.123457Z", version=None).status == "claimed"
        assert claim("old_to_old", "2026-12-01T00:00:00.123456+00:00", version=1).status == "idempotency_conflict"
        assert claim("old_to_old", "2026-12-01T00:00:00.123457Z", version=None).status == "busy"
        for resource, first_instant, second_instant in (
            ("old_whole", "2026-12-31T23:59:59+00:00", "2026-12-31T23:59:59.000Z"),
            ("old_carry", "2026-12-31T23:59:59.999Z", "2027-01-01T00:00:00.000Z"),
            ("old_carry_reverse", "2027-01-01T00:00:00.000Z", "2026-12-31T23:59:59.999999+00:00"),
        ):
            assert claim(resource, first_instant, version=None).status == "claimed"
            assert claim(resource, second_instant, version=None).status == "idempotency_conflict"
            assert claim(resource, first_instant, version=None).status == "busy"
        assert claim("different_milli", "2026-12-01T00:00:00.1231007Z").status == "claimed"
        assert claim("different_milli", "2026-12-01T00:00:00.124Z", version=None).status == "claimed"

        # Coexisting historical rows must not prevent an exact marked replay.
        assert claim("exact_wins", "2026-12-01T00:00:00.12345671Z").status == "claimed"
        old = claim("old_to_move", "2026-12-01T00:00:00.123456Z", version=None)
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                "UPDATE bursar.billing_events SET provider_event_id = %s WHERE id = %s",
                ("dodo:payment.succeeded:exact_wins:2026-12-01T00:00:00.123456Z", old.billing_event_id),
            )
        assert claim("exact_wins", "2026-12-01T00:00:00.12345671Z").status == "busy"
        assert claim("exact_wins", "2026-12-01T00:00:00.12345671Z", amount=101).status == "idempotency_conflict"

        start = Barrier(2)

        def race_unmarked(marked: bool):
            instant = "2026-12-01T00:00:00.9876547Z" if marked else "2026-12-01T00:00:00.987654Z"
            key = f"dodo:payment.succeeded:race_old:{instant}"
            value = {
                "provider": "dodo",
                "eventId": key,
                "eventType": "payment.succeeded",
                "payment": {"providerPaymentId": "race_old", "amountMinor": 100},
            }
            if marked:
                value["__bursarDodoIdentity"] = 2
            with PostgresBillingStore(pg_database_url, tenant_id=TEST_TENANT_ID, provider_environment="test") as worker:
                start.wait(timeout=10)
                return worker.claim_billing_event("dodo", key, "payment.succeeded", value)

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(race_unmarked, (False, True)))
        assert sorted(result.status for result in results) == ["claimed", "idempotency_conflict"]

    def test_claim_normalizes_typed_instants_and_preserves_archived_envelope(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        original = {
            "invoice": {"periodStart": "2026-12-01T00:00:00.123400+00:00", "amountDueMinor": 500},
            "subscription": {"cancelAtPeriodEnd": False},
            "metadata": {"when": "original"},
        }
        equivalent = deepcopy(original)
        equivalent["invoice"]["periodStart"] = "2026-12-01T00:00:00.1234Z"
        for event_key in ("canonical-instant", "legacy-instant"):
            claim = bs.claim_billing_event(PROVIDER, event_key, "invoice.created", original)
            assert claim.status == "claimed" and claim.claim_token
            assert bs.complete_billing_event(PROVIDER, event_key, claim.claim_token)
            with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
                _bind_tenant(cursor)
                cursor.execute(
                    "SELECT envelope FROM bursar.billing_event_payloads WHERE event_id = %s", (claim.billing_event_id,)
                )
                assert cursor.fetchone() == (original,)
                if event_key == "legacy-instant":
                    cursor.execute(
                        """UPDATE bursar.billing_events SET envelope_digest = pg_catalog.sha256(
                        convert_to(%s::jsonb::text, 'UTF8')) WHERE id = %s""",
                        (Json(original), claim.billing_event_id),
                    )
            assert bs.claim_billing_event(PROVIDER, event_key, "invoice.created", equivalent).status == "duplicate"
            changed = deepcopy(equivalent)
            changed["invoice"]["amountDueMinor"] = 501
            assert (
                bs.claim_billing_event(PROVIDER, event_key, "invoice.created", changed).status == "idempotency_conflict"
            )
            changed = deepcopy(equivalent)
            changed["invoice"]["periodStart"] = "2026-12-01T00:00:01.1234Z"
            assert (
                bs.claim_billing_event(PROVIDER, event_key, "invoice.created", changed).status == "idempotency_conflict"
            )
            changed = deepcopy(equivalent)
            changed["subscription"].pop("cancelAtPeriodEnd")
            assert bs.claim_billing_event(PROVIDER, event_key, "invoice.created", changed).status == (
                "duplicate" if event_key == "legacy-instant" else "idempotency_conflict"
            )
            changed = deepcopy(equivalent)
            changed["metadata"]["when"] = "changed"
            assert (
                bs.claim_billing_event(PROVIDER, event_key, "invoice.created", changed).status == "idempotency_conflict"
            )
            if event_key == "legacy-instant":
                with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
                    _bind_tenant(cursor)
                    cursor.execute(
                        "DELETE FROM bursar.billing_event_payloads WHERE event_id = %s", (claim.billing_event_id,)
                    )
                assert bs.claim_billing_event(PROVIDER, event_key, "invoice.created", original).status == "duplicate"
                assert (
                    bs.claim_billing_event(PROVIDER, event_key, "invoice.created", equivalent).status
                    == "idempotency_conflict"
                )
        lifecycle = {"subscription": {"providerSubscriptionId": "sub-1", "cancelAtPeriodEnd": False}}
        claim = bs.claim_billing_event(PROVIDER, "lifecycle-flag", "subscription.updated", lifecycle)
        assert claim.status == "claimed" and claim.claim_token
        assert bs.complete_billing_event(PROVIDER, "lifecycle-flag", claim.claim_token)
        omitted = {"subscription": {"providerSubscriptionId": "sub-1"}}
        assert (
            bs.claim_billing_event(PROVIDER, "lifecycle-flag", "subscription.updated", omitted).status
            == "idempotency_conflict"
        )

    def test_event_idempotency(self, pg_database_url: str, pg_store: object) -> None:
        _bs, _cm, sink = _make_components(pg_database_url, pg_store)
        event = BillingEvent(
            provider=PROVIDER,
            event_id=EVENT_ID,
            event_type=BillingEventType.customer_created,
            occurred_at=_now(),
            account_id=USER_ID,
            customer=BillingCustomerInfo(provider_customer_id="cus_event_idempotency"),
        )
        r1 = sink.ingest_billing_event(event)
        assert r1.handled is True
        r2 = sink.ingest_billing_event(event)
        assert r2.action == "duplicate"

    def test_event_claim_complete_fail_cycle(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        c1 = bs.claim_billing_event(PROVIDER, "evt_claim_cycle", "test.event")
        assert c1.status == "claimed"
        assert c1.claim_token is not None
        assert bs.complete_billing_event(PROVIDER, "evt_claim_cycle", c1.claim_token)
        assert not bs.complete_billing_event(PROVIDER, "evt_claim_cycle", c1.claim_token)
        c2 = bs.claim_billing_event(PROVIDER, "evt_claim_cycle", "test.event")
        assert c2.status == "duplicate"

    def test_event_fail_then_reclaim(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        c1 = bs.claim_billing_event(PROVIDER, "evt_fail_retry", "test.event")
        assert c1.status == "claimed"
        assert c1.claim_token is not None
        assert bs.fail_billing_event(PROVIDER, "evt_fail_retry", c1.claim_token)
        c2 = bs.claim_billing_event(PROVIDER, "evt_fail_retry", "test.event")
        assert c2.status == "claimed"
        assert c2.claim_token is not None
        assert not bs.complete_billing_event(PROVIDER, "evt_fail_retry", c1.claim_token)
        assert bs.complete_billing_event(PROVIDER, "evt_fail_retry", c2.claim_token)

    def test_invalid_event_claim_does_not_store_an_event(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)

        result = bs.claim_billing_event(PROVIDER, "evt_invalid_claim", "")

        assert result.status == "invalid_request"
        assert result.billing_event_id is None
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT count(*)::integer
                FROM bursar.billing_events
                WHERE tenant_id = %s::uuid
                  AND provider = %s
                  AND provider_environment = 'test'
                  AND provider_event_id = %s
                """,
                (TEST_TENANT_ID, PROVIDER, "evt_invalid_claim"),
            )
            assert cursor.fetchone() == (0,)

    def test_idempotency_conflict_preserves_the_original_event_and_payload(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        event_id = "evt_claim_conflict"
        first = bs.claim_billing_event(PROVIDER, event_id, "test.event", {"amount": 100})
        assert first.status == "claimed"
        assert first.claim_token is not None
        assert first.billing_event_id is not None
        assert bs.complete_billing_event(PROVIDER, event_id, first.claim_token) is True

        conflict = bs.claim_billing_event(PROVIDER, event_id, "test.event", {"amount": 200})

        assert conflict.status == "idempotency_conflict"
        assert conflict.billing_event_id == first.billing_event_id
        assert conflict.claim_token is None
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT event.id,
                       event.status,
                       event.attempt_count,
                       (SELECT count(*)::integer
                        FROM bursar.billing_event_payloads AS payload
                        WHERE payload.event_id = event.id) AS payload_count
                FROM bursar.billing_events AS event
                WHERE event.tenant_id = %s::uuid
                  AND event.provider = %s
                  AND event.provider_environment = 'test'
                  AND event.provider_event_id = %s
                """,
                (TEST_TENANT_ID, PROVIDER, event_id),
            )
            assert cursor.fetchall() == [(first.billing_event_id, "completed", 1, 1)]

    def test_retry_exhaustion_preserves_the_terminal_event_claim(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        event_id = "evt_claim_exhausted"
        first = bs.claim_billing_event(PROVIDER, event_id, "test.event")
        assert first.status == "claimed"
        assert first.claim_token is not None
        assert first.billing_event_id is not None
        assert bs.fail_billing_event(PROVIDER, event_id, first.claim_token, "attempt 1") is True

        for attempt in range(2, 4):
            retry = bs.claim_billing_event(PROVIDER, event_id, "test.event")
            assert retry.status == "claimed"
            assert retry.claim_token is not None
            assert retry.billing_event_id == first.billing_event_id
            assert bs.claim_billing_event(PROVIDER, event_id, "test.event").status == "busy"
            assert bs.fail_billing_event(PROVIDER, event_id, retry.claim_token, f"attempt {attempt}") is True

        exhausted = bs.claim_billing_event(PROVIDER, event_id, "test.event")

        assert exhausted.status == "max_retries_exceeded"
        assert exhausted.billing_event_id == first.billing_event_id
        assert exhausted.claim_token is None
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT event.id,
                       event.status,
                       event.attempt_count,
                       (SELECT count(*)::integer
                        FROM bursar.billing_event_payloads AS payload
                        WHERE payload.event_id = event.id) AS payload_count
                FROM bursar.billing_events AS event
                WHERE event.tenant_id = %s::uuid
                  AND event.provider = %s
                  AND event.provider_environment = 'test'
                  AND event.provider_event_id = %s
                """,
                (TEST_TENANT_ID, PROVIDER, event_id),
            )
            assert cursor.fetchall() == [(first.billing_event_id, "failed", 3, 1)]

    @pytest.mark.concurrency
    def test_concurrent_event_claims_admit_one_worker(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        barrier = Barrier(12)

        def claim(_: int):
            pool = psycopg2.pool.ThreadedConnectionPool(1, 1, pg_database_url)
            local = PostgresBillingStore(
                tenant_id=TEST_TENANT_ID,
                provider_environment="test",
                pool=pool,
            )
            try:
                barrier.wait(timeout=30)
                return local.claim_billing_event(PROVIDER, "evt_concurrent_claim", "test.event")
            finally:
                local.close()
                pool.closeall()

        with ThreadPoolExecutor(max_workers=12) as executor:
            claims = list(executor.map(claim, range(12)))
        assert sum(c.status == "claimed" for c in claims) == 1
        assert sum(c.status == "busy" for c in claims) == 11
        winner = next(c for c in claims if c.status == "claimed")
        assert winner.claim_token is not None
        bs.complete_billing_event(PROVIDER, "evt_concurrent_claim", winner.claim_token)
        assert bs.claim_billing_event(PROVIDER, "evt_concurrent_claim", "test.event").status == "duplicate"

    def test_event_handler_dispatched_for_matching_event(self, pg_database_url: str, pg_store: object) -> None:
        """Mirrors JavaScript test: eventHandlers dispatch on matching event type."""
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)

        called = False

        def handler(event: BillingEvent, user_id: str) -> None:
            nonlocal called
            called = True

        sink = BillingService(
            bs,
            provisioning=_cm,
            options=BillingServiceOptions(
                event_handlers={
                    BillingEventType.subscription_trial_will_end: handler,
                }
            ),
        )
        result = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_handler_test",
                event_type=BillingEventType.subscription_trial_will_end,
                occurred_at=_now(),
                account_id=USER_ID,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id="sub_handler_test",
                ),
            ),
        )
        assert result.handled is True
        assert called is True


# ── Topup credits ──────────────────────────────────────────────────────


class TestTopup:
    @pytest.mark.concurrency
    def test_concurrent_grant_calls_post_one_payment_once(self, pg_database_url: str, pg_store: object) -> None:
        store, credits, _ = _make_components(pg_database_url, pg_store)
        topup = store.resolve_credit_topup(PROVIDER, price_id=PRICE_ID_TOPUP)
        assert topup is not None
        payment_id = store.upsert_billing_payment(
            BillingPaymentUpsert(
                provider=PROVIDER,
                provider_payment_id="pay_direct_grant",
                user_id=USER_ID,
                amount_minor=1000,
                tax_minor=0,
                currency="USD",
                purpose="credit_topup",
                status="succeeded",
                provider_updated_at=_now(),
            )
        )
        grant = BillingCreditGrantCreate(
            payment_id=payment_id, topup_id=topup.topup_id, configured_credits=Decimal("1000"), quantity=1
        )
        # Bypass webhook claim serialization and race the posting RPC itself.
        barrier = Barrier(4)

        def post(_: int):
            worker = PostgresBillingStore(pg_database_url, tenant_id=TEST_TENANT_ID, provider_environment="test")
            try:
                barrier.wait(timeout=30)
                return worker.grant_billing_credit(grant)
            finally:
                worker.close()

        with ThreadPoolExecutor(max_workers=4) as executor:
            receipts = list(executor.map(post, range(4)))
        assert all(receipt.error_code is None for receipt in receipts)
        assert len({receipt.ledger_entry_id for receipt in receipts}) == 1
        assert sum(receipt.replayed for receipt in receipts) == 3
        with pytest.raises(StoreError):
            store.grant_billing_credit(grant.model_copy(update={"quantity": 2}))
        assert credits.get_balance(USER_ID).balance == Decimal("1000")

    def test_compute_topup_credits(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        topup = bs.resolve_credit_topup(PROVIDER, price_id=PRICE_ID_TOPUP)
        assert topup is not None
        assert bs.compute_topup_credits(2000, topup) == 2000

    def test_compute_topup_credits_odd_amount(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)
        topup = bs.resolve_credit_topup(PROVIDER, price_id=PRICE_ID_TOPUP)
        assert topup is not None
        assert bs.compute_topup_credits(1999, topup) == 0


# ── BillingService lifecycle ───────────────────────────────────────────────


class TestBillingServiceLifecycle:
    def test_customer_deletion_revokes_entitlement_and_isolates_callback_failure(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        bs, cm, _sink = _make_components(pg_database_url, pg_store)
        callback_events: list[str] = []

        def failing_callback(event: BillingEvent, account_id: str) -> None:
            callback_events.append(f"{event.event_type.value}:{account_id}")
            raise RuntimeError("downstream callback unavailable")

        sink = BillingService(
            bs,
            provisioning=cm,
            options=BillingServiceOptions(event_handlers={BillingEventType.customer_deleted: failing_callback}),
        )
        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_customer_delete_setup",
                event_type=BillingEventType.customer_created,
                occurred_at=_now(),
                account_id=USER_ID,
                customer=BillingCustomerInfo(provider_customer_id=CUSTOMER_ID),
            )
        )
        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_customer_delete_subscription",
                event_type=BillingEventType.subscription_created,
                occurred_at=_now(),
                account_id=USER_ID,
                customer=BillingCustomerInfo(provider_customer_id=CUSTOMER_ID),
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=SUB_ID,
                    status=BillingSubscriptionStatus.active,
                    refs=ProviderRef(product_id=PRODUCT_ID, price_id=PRICE_ID),
                ),
            )
        )
        assert cm.get_user_plan(USER_ID).plan_key == "pro"

        deleted = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_customer_delete",
                event_type=BillingEventType.customer_deleted,
                occurred_at=_now(),
                customer=BillingCustomerInfo(provider_customer_id=CUSTOMER_ID),
            )
        )
        assert deleted.handled is True
        assert deleted.action == "customer_deleted"
        assert callback_events == [f"customer.deleted:{USER_ID}"]
        assert cm.get_user_plan(USER_ID).plan_id is None

        replay = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_customer_delete",
                event_type=BillingEventType.customer_deleted,
                occurred_at=_now(),
                customer=BillingCustomerInfo(provider_customer_id=CUSTOMER_ID),
            )
        )
        assert replay.handled is True
        assert replay.action == "duplicate"

    def test_checkout_subscription_plan_change_and_cancellation_variants(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        bs, cm, sink = _make_components(pg_database_url, pg_store)
        intent = sink.create_or_get_checkout_intent(
            CheckoutIntentCreate(
                subject_id=USER_ID2,
                provider=PROVIDER,
                operation_key="checkout-subscription-lifecycle",
                checkout_kind="subscription",
                product_key="pro_monthly",
                request_digest="22" * 32,
                expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            )
        )
        subscription = BillingSubscriptionInfo(
            provider_subscription_id=SUB_ID2,
            status=BillingSubscriptionStatus.active,
            refs=ProviderRef(product_id=PRODUCT_ID, price_id=PRICE_ID),
            interval="month",
            interval_count=1,
        )
        checkout = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_checkout_subscription",
                event_type=BillingEventType.checkout_completed,
                occurred_at=_now(),
                account_id=USER_ID2,
                customer=BillingCustomerInfo(provider_customer_id=CUSTOMER_ID2),
                subscription=subscription,
                metadata={"checkout_intent_id": intent.id},
            )
        )
        assert checkout.handled is True
        assert checkout.action == "subscription_created"
        completed_intent = sink.get_checkout_intent(intent.id, USER_ID2)
        assert completed_intent is not None
        assert completed_intent.status == "completed"
        assert cm.get_user_plan(USER_ID2).plan_key == "pro"

        changed = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_subscription_plan_changed",
                event_type=BillingEventType.subscription_plan_changed,
                occurred_at=_now(),
                account_id=USER_ID2,
                subscription=subscription.model_copy(
                    update={
                        "refs": ProviderRef(product_id=PRODUCT_ID, price_id="price_yearly_10000"),
                        "status": BillingSubscriptionStatus.active,
                    }
                ),
            )
        )
        assert changed.action == "plan_changed"
        assert cm.get_user_plan(USER_ID2).plan_key == "enterprise"

        scheduled = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_subscription_cancel_scheduled",
                event_type=BillingEventType.subscription_cancellation_scheduled,
                occurred_at=_now(),
                account_id=USER_ID2,
                subscription=subscription,
            )
        )
        assert scheduled.action == "cancellation_scheduled"
        scheduled_state = bs.get_billing_subscription(PROVIDER, SUB_ID2)
        assert scheduled_state is not None
        assert scheduled_state.cancel_at_period_end is True

        unscheduled = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_subscription_cancel_unscheduled",
                event_type=BillingEventType.subscription_cancellation_unscheduled,
                occurred_at=_now(),
                account_id=USER_ID2,
                subscription=subscription,
            )
        )
        assert unscheduled.action == "cancellation_unscheduled"
        unscheduled_state = bs.get_billing_subscription(PROVIDER, SUB_ID2)
        assert unscheduled_state is not None
        assert unscheduled_state.cancel_at_period_end is False

        canceled = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_subscription_canceled_variant",
                event_type=BillingEventType.subscription_canceled,
                occurred_at=_now(),
                account_id=USER_ID2,
                subscription=subscription.model_copy(update={"status": BillingSubscriptionStatus.canceled}),
            )
        )
        assert canceled.action == "subscription_canceled"
        canceled_state = bs.get_billing_subscription(PROVIDER, SUB_ID2)
        assert canceled_state is not None
        assert canceled_state.status == BillingSubscriptionStatus.canceled
        assert cm.get_user_plan(USER_ID2).plan_id is None

    def test_subscription_lifecycle_full(self, pg_database_url: str, pg_store: object) -> None:
        bs, cm, sink = _make_components(pg_database_url, pg_store)

        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_customer_1",
                event_type=BillingEventType.customer_created,
                occurred_at=_now(),
                account_id=USER_ID,
                customer=BillingCustomerInfo(provider_customer_id=CUSTOMER_ID),
            )
        )
        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_sub_create_1",
                event_type=BillingEventType.subscription_created,
                occurred_at=_now(),
                account_id=USER_ID,
                customer=BillingCustomerInfo(provider_customer_id=CUSTOMER_ID),
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=SUB_ID,
                    status=BillingSubscriptionStatus.active,
                    period_start="2025-06-01T00:00:00Z",
                    period_end="2025-07-01T00:00:00Z",
                    refs=ProviderRef(product_id=PRODUCT_ID, price_id=PRICE_ID),
                    interval="month",
                    interval_count=1,
                ),
            )
        )

        stored_sub = bs.get_billing_subscription(PROVIDER, SUB_ID)
        assert stored_sub is not None
        assert stored_sub.current_period_start is not None
        assert stored_sub.current_period_start.startswith("2025-06-01")
        assert stored_sub.current_period_end is not None
        assert stored_sub.current_period_end.startswith("2025-07-01")
        assert stored_sub.interval == "month"
        assert stored_sub.interval_count == 1

        plan = cm.get_user_plan(USER_ID)
        assert plan.plan_id is not None
        assert plan.plan_assigned_at is not None

        cancel_result = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_sub_cancel_1",
                event_type=BillingEventType.subscription_canceled,
                occurred_at=_now(),
                account_id=USER_ID,
                customer=BillingCustomerInfo(provider_customer_id=CUSTOMER_ID),
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=SUB_ID,
                    status=BillingSubscriptionStatus.canceled,
                    refs=ProviderRef(product_id=PRODUCT_ID, price_id=PRICE_ID),
                ),
            )
        )
        assert cancel_result.handled is True
        assert cancel_result.action == "subscription_canceled"

        plan2 = cm.get_user_plan(USER_ID)
        assert plan2.plan_id is None

    def test_stale_subscription_events_cannot_revoke_or_resurrect_access(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        bs, cm, sink = _make_components(pg_database_url, pg_store)
        active_at = "2026-08-20T10:00:02+00:00"
        canceled_at = "2026-08-20T10:00:03+00:00"
        stale_at = "2026-08-20T10:00:01+00:00"
        subscription_id = "sub_stale_entitlement"

        active = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_stale_entitlement_active",
                event_type=BillingEventType.subscription_renewed,
                occurred_at=active_at,
                account_id=USER_ID4,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription_id,
                    status=BillingSubscriptionStatus.active,
                    refs=ProviderRef(product_id=PRODUCT_ID, price_id=PRICE_ID),
                ),
            )
        )
        assert active.action == "subscription_renewed"
        assert cm.get_user_plan(USER_ID4).plan_key == "pro"

        stale_cancel = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_stale_entitlement_cancel",
                event_type=BillingEventType.subscription_canceled,
                occurred_at=stale_at,
                account_id=USER_ID4,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription_id,
                    status=BillingSubscriptionStatus.canceled,
                    refs=ProviderRef(product_id=PRODUCT_ID, price_id=PRICE_ID),
                ),
            )
        )
        assert stale_cancel.action == "stale_subscription_event"
        assert cm.get_user_plan(USER_ID4).plan_key == "pro"

        canceled = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_current_entitlement_cancel",
                event_type=BillingEventType.subscription_canceled,
                occurred_at=canceled_at,
                account_id=USER_ID4,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription_id,
                    status=BillingSubscriptionStatus.canceled,
                    refs=ProviderRef(product_id=PRODUCT_ID, price_id=PRICE_ID),
                ),
            )
        )
        assert canceled.action == "subscription_canceled"
        assert cm.get_user_plan(USER_ID4).plan_id is None

        stale_resume = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_stale_entitlement_resume",
                event_type=BillingEventType.subscription_resumed,
                occurred_at=active_at,
                account_id=USER_ID4,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription_id,
                    status=BillingSubscriptionStatus.active,
                    refs=ProviderRef(product_id=PRODUCT_ID, price_id=PRICE_ID),
                ),
            )
        )
        assert stale_resume.action == "stale_subscription_event"
        assert cm.get_user_plan(USER_ID4).plan_id is None
        stored = bs.get_billing_subscription(PROVIDER, subscription_id)
        assert stored is not None
        assert stored.status == BillingSubscriptionStatus.canceled

    def test_equal_timestamp_distinct_event_is_fenced_but_same_event_replays(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        bs, _cm, sink = _make_components(pg_database_url, pg_store)
        timestamp = "2026-08-20T10:01:00+00:00"
        subscription_id = "sub_equal_timestamp"
        callbacks: list[str] = []
        sink = BillingService(
            bs,
            provisioning=object(),  # type: ignore[arg-type]
            options=BillingServiceOptions(
                event_handlers={
                    BillingEventType.subscription_renewed: (lambda event, _user_id: callbacks.append(event.event_id))
                }
            ),
        )

        def renewal(event_id: str) -> BillingEvent:
            return BillingEvent(
                provider=PROVIDER,
                event_id=event_id,
                event_type=BillingEventType.subscription_renewed,
                occurred_at=timestamp,
                account_id=USER_ID5,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=subscription_id,
                    status=BillingSubscriptionStatus.active,
                    refs=ProviderRef(product_id=PRODUCT_ID, price_id=PRICE_ID),
                ),
            )

        first = sink.ingest_billing_event(renewal("evt_equal_timestamp_first"))
        second = sink.ingest_billing_event(renewal("evt_equal_timestamp_second"))

        assert first.action == "subscription_renewed"
        assert second.action == "stale_subscription_event"
        assert callbacks == ["evt_equal_timestamp_first"]

        subscription = bs.get_billing_subscription(PROVIDER, subscription_id)
        assert subscription is not None
        assert subscription.subscription_id is not None
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT id
                FROM bursar.billing_events
                WHERE provider = %s
                  AND provider_environment = 'test'
                  AND provider_event_id = %s
                """,
                (PROVIDER, "evt_equal_timestamp_first"),
            )
            billing_event_id = cursor.fetchone()[0]  # type: ignore[reportOptionalSubscript]
        assert (
            bs.reconcile_subscription_entitlement(
                USER_ID5,
                subscription.subscription_id,
                billing_event_id,
                BillingSubscriptionStatus.active,
                timestamp,
                None,
                True,
                "subscription_active",
            )
            == "applied"
        )

    @pytest.mark.concurrency
    def test_concurrent_stale_active_and_newer_terminal_event_converge_terminal(
        self,
        pg_database_url: str,
        pg_store: object,
    ) -> None:
        _bs, cm, _sink = _make_components(pg_database_url, pg_store)
        barrier = Barrier(2)
        subscription_id = "sub_concurrent_entitlement"

        def ingest(*, event_id: str, event_type: BillingEventType, status: BillingSubscriptionStatus, at: str):
            local_store = PostgresBillingStore(
                pg_database_url,
                tenant_id=TEST_TENANT_ID,
                provider_environment="test",
            )
            local_sink = BillingService(local_store, provisioning=object())  # type: ignore[arg-type]
            try:
                barrier.wait(timeout=30)
                return local_sink.ingest_billing_event(
                    BillingEvent(
                        provider=PROVIDER,
                        event_id=event_id,
                        event_type=event_type,
                        occurred_at=at,
                        account_id=USER_ID4,
                        subscription=BillingSubscriptionInfo(
                            provider_subscription_id=subscription_id,
                            status=status,
                            refs=ProviderRef(product_id=PRODUCT_ID, price_id=PRICE_ID),
                        ),
                    )
                )
            finally:
                local_store.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            older = executor.submit(
                ingest,
                event_id="evt_concurrent_entitlement_active",
                event_type=BillingEventType.subscription_renewed,
                status=BillingSubscriptionStatus.active,
                at="2026-08-20T10:02:00+00:00",
            )
            newer = executor.submit(
                ingest,
                event_id="evt_concurrent_entitlement_canceled",
                event_type=BillingEventType.subscription_canceled,
                status=BillingSubscriptionStatus.canceled,
                at="2026-08-20T10:02:01+00:00",
            )
            results = [older.result(timeout=60), newer.result(timeout=60)]

        assert all(result.handled for result in results)
        assert cm.get_user_plan(USER_ID4).plan_id is None
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT subscription.status, assignment.source_type,
                       subscription.entitlement_selected_at IS NOT NULL
                       AND subscription.entitlement_deselected_at IS NULL
                FROM bursar.billing_subscriptions AS subscription
                LEFT JOIN bursar.credit_accounts AS account
                  ON account.subject_id = subscription.subject_id
                 AND account.account_kind = 'personal'
                LEFT JOIN bursar.account_plan_assignments AS assignment
                  ON assignment.account_id = account.id
                WHERE subscription.provider = %s
                  AND subscription.provider_subscription_id = %s
                """,
                (PROVIDER, subscription_id),
            )
            row = cursor.fetchone()
            assert row is not None
            status, source_type, selected = row
            assert status == "canceled"
            assert source_type is None
            assert selected is False

    def test_topup_credit_grant(self, pg_database_url: str, pg_store: object) -> None:
        _bs, cm, sink = _make_components(pg_database_url, pg_store)

        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_customer_2",
                event_type=BillingEventType.customer_created,
                occurred_at=_now(),
                account_id=USER_ID2,
                customer=BillingCustomerInfo(provider_customer_id=CUSTOMER_ID2),
            )
        )
        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_payment_2",
                event_type=BillingEventType.payment_succeeded,
                occurred_at=_now(),
                account_id=USER_ID2,
                customer=BillingCustomerInfo(provider_customer_id=CUSTOMER_ID2),
                payment=BillingPaymentInfo(
                    provider_payment_id="py_test456",
                    amount_minor=2000,
                    tax_minor=0,
                    currency="USD",
                    refs=ProviderRef(product_id="prod_topup", price_id=PRICE_ID_TOPUP),
                    purpose="credit_topup",
                    status="succeeded",
                ),
            )
        )

        balance = cm.get_balance(USER_ID2)
        assert balance.balance == Decimal("2000")

    def test_partial_usage_refund_restores_last_spent_source_of_merged_lot(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        _store, credits, billing = _make_components(pg_database_url, pg_store)
        config = deepcopy(PRICING_DICT)
        config["commerce"]["offers"]["standard_topup"]["lot_behavior"] = "merge_and_refresh"
        credits.catalog.publish_and_activate(config)
        credits.add_credits(USER_ID, Decimal("3"), bucket="purchased", idempotency_key="first-source")
        billing.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="merged-topup",
                event_type=BillingEventType.payment_succeeded,
                occurred_at=_now(),
                account_id=USER_ID,
                customer=BillingCustomerInfo(provider_customer_id="merged-customer"),
                payment=BillingPaymentInfo(
                    provider_payment_id="merged-payment",
                    amount_minor=1000,
                    tax_minor=0,
                    currency="USD",
                    refs=ProviderRef(price_id=PRICE_ID_TOPUP),
                    purpose="credit_topup",
                    status="succeeded",
                ),
            )
        )
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                "SELECT entry_id, error_code FROM bursar.post_credit(%s, 'usage', -5, 'inference', 'spend')",
                (USER_ID,),
            )
            debit_id, error = cursor.fetchone()  # type: ignore[reportGeneralTypeIssues]
            assert error is None
            cursor.execute("SELECT count(*) FROM bursar.credit_lot_allocations WHERE debit_entry_id = %s", (debit_id,))
            assert cursor.fetchone() == (1,)
        refund = credits.refund_credits(debit_id, amount=Decimal("2"), idempotency_key="partial-refund")
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT source.source_type, restored.amount
                FROM bursar.credit_lot_restorations AS lot
                JOIN bursar.credit_lot_source_restorations AS restored ON restored.lot_restoration_id = lot.id
                JOIN bursar.credit_lot_source_allocations AS allocation ON allocation.id = restored.source_allocation_id
                JOIN bursar.credit_lot_sources AS source ON source.id = allocation.lot_source_id
                WHERE lot.refund_entry_id = %s
                """,
                (refund.refund_entry_id,),
            )
            assert cursor.fetchall() == [("topup", Decimal("2"))]

    def test_refund_clawback_deducts_credits(self, pg_database_url: str, pg_store: object) -> None:
        _bs, cm, sink = _make_components(pg_database_url, pg_store)
        uid = "00000000-0000-0000-0000-000000000005"
        payment_id = "py_refund_clawback"

        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_cus_refund",
                event_type=BillingEventType.customer_created,
                occurred_at=_now(),
                account_id=uid,
                customer=BillingCustomerInfo(provider_customer_id="cus_refund_test"),
            )
        )
        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_pay_refund",
                event_type=BillingEventType.payment_succeeded,
                occurred_at=_now(),
                account_id=uid,
                customer=BillingCustomerInfo(provider_customer_id="cus_refund_test"),
                payment=BillingPaymentInfo(
                    provider_payment_id=payment_id,
                    amount_minor=2000,
                    tax_minor=0,
                    currency="USD",
                    refs=ProviderRef(product_id="prod_topup", price_id=PRICE_ID_TOPUP),
                    purpose="credit_topup",
                    status="succeeded",
                ),
            )
        )
        balance_after_grant = cm.get_balance(uid)
        assert balance_after_grant.balance == Decimal("2000")

        result = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_refund_1",
                event_type=BillingEventType.refund_created,
                occurred_at=_now(),
                account_id=uid,
                customer=BillingCustomerInfo(provider_customer_id="cus_refund_test"),
                refund=BillingRefundInfo(
                    provider_refund_id="refund_1",
                    provider_payment_id=payment_id,
                    amount_minor=2000,
                    currency="USD",
                    status="succeeded",
                ),
            )
        )
        assert result.handled is True
        balance_after_refund = cm.get_balance(uid)
        assert balance_after_refund.balance == Decimal("0")

    def test_partial_refund_rounds_credit_clawback_to_six_places(self, pg_database_url: str, pg_store: object) -> None:
        _bs, cm, sink = _make_components(pg_database_url, pg_store)
        precise_config = deepcopy(PRICING_DICT)
        precise_config["commerce"]["offers"]["standard_topup"]["credits_per_unit"] = "1234.567891"
        cm.catalog.publish_and_activate(precise_config)

        uid = USER_ID5
        payment_id = "py_refund_partial_precision"
        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_pay_refund_partial_precision",
                event_type=BillingEventType.payment_succeeded,
                occurred_at=_now(),
                account_id=uid,
                payment=BillingPaymentInfo(
                    provider_payment_id=payment_id,
                    amount_minor=1000,
                    tax_minor=0,
                    currency="USD",
                    refs=ProviderRef(product_id="prod_topup", price_id=PRICE_ID_TOPUP),
                    purpose="credit_topup",
                    status="succeeded",
                ),
            )
        )
        assert cm.get_balance(uid).balance == Decimal("1234.567891")

        result = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_refund_partial_precision",
                event_type=BillingEventType.refund_created,
                occurred_at=_now(),
                account_id=uid,
                refund=BillingRefundInfo(
                    provider_refund_id="refund_partial_precision",
                    provider_payment_id=payment_id,
                    amount_minor=1,
                    currency="USD",
                    status="succeeded",
                ),
            )
        )
        assert result.handled is True
        assert cm.get_balance(uid).balance == Decimal("1233.333323")

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT allocation.credit_amount, COUNT(ledger.id)
                FROM bursar.billing_refund_grants AS allocation
                JOIN bursar.billing_refunds AS refund ON refund.id = allocation.refund_id
                JOIN bursar.credit_ledger_entries AS ledger ON ledger.id = allocation.ledger_entry_id
                WHERE refund.provider = %s AND refund.provider_refund_id = %s
                GROUP BY allocation.credit_amount
                """,
                (PROVIDER, "refund_partial_precision"),
            )
            assert cursor.fetchone() == (Decimal("1.234568"), 1)

    def test_duplicate_refund_identity_with_new_event_id_replays_one_clawback(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        _bs, cm, sink = _make_components(pg_database_url, pg_store)
        uid = USER_ID4
        payment_id = "py_refund_duplicate_identity"
        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_pay_refund_duplicate_identity",
                event_type=BillingEventType.payment_succeeded,
                occurred_at=_now(),
                account_id=uid,
                payment=BillingPaymentInfo(
                    provider_payment_id=payment_id,
                    amount_minor=2000,
                    tax_minor=0,
                    currency="USD",
                    refs=ProviderRef(product_id="prod_topup", price_id=PRICE_ID_TOPUP),
                    purpose="credit_topup",
                    status="succeeded",
                ),
            )
        )
        refund = BillingRefundInfo(
            provider_refund_id="refund_duplicate_identity",
            provider_payment_id=payment_id,
            amount_minor=2000,
            currency="USD",
            status="succeeded",
        )
        first = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_refund_duplicate_identity_1",
                event_type=BillingEventType.refund_created,
                occurred_at=_now(),
                account_id=uid,
                refund=refund,
            )
        )
        second = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_refund_duplicate_identity_2",
                event_type=BillingEventType.refund_created,
                occurred_at=_now(),
                account_id=uid,
                refund=refund,
            )
        )
        assert first.handled is True
        assert second.handled is True
        assert second.action == "refund_clawback"
        assert cm.get_balance(uid).balance == Decimal("0")

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM bursar.billing_refunds
                     WHERE provider = %s AND provider_refund_id = %s),
                    (SELECT COUNT(*) FROM bursar.billing_refund_grants AS allocation
                     JOIN bursar.billing_refunds AS refund ON refund.id = allocation.refund_id
                     WHERE refund.provider = %s AND refund.provider_refund_id = %s),
                    (SELECT COUNT(*) FROM bursar.credit_ledger_entries AS ledger
                     JOIN bursar.credit_accounts AS account ON account.id = ledger.account_id
                     WHERE account.subject_id = %s::uuid AND ledger.kind = 'refund_clawback')
                """,
                (PROVIDER, "refund_duplicate_identity", PROVIDER, "refund_duplicate_identity", uid),
            )
            assert cursor.fetchone() == (1, 1, 1)

    @pytest.mark.concurrency
    def test_concurrent_distinct_events_same_refund_identity_post_once(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        _bs, cm, sink = _make_components(pg_database_url, pg_store)
        uid = USER_ID
        payment_id = "py_refund_concurrent_identity"
        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_pay_refund_concurrent_identity",
                event_type=BillingEventType.payment_succeeded,
                occurred_at=_now(),
                account_id=uid,
                payment=BillingPaymentInfo(
                    provider_payment_id=payment_id,
                    amount_minor=2000,
                    tax_minor=0,
                    currency="USD",
                    refs=ProviderRef(product_id="prod_topup", price_id=PRICE_ID_TOPUP),
                    purpose="credit_topup",
                    status="succeeded",
                ),
            )
        )
        refund = BillingRefundInfo(
            provider_refund_id="refund_concurrent_identity",
            provider_payment_id=payment_id,
            amount_minor=2000,
            currency="USD",
            status="succeeded",
        )
        barrier = Barrier(8)

        def ingest(index: int):
            local_store = PostgresBillingStore(
                pg_database_url,
                tenant_id=TEST_TENANT_ID,
                provider_environment="test",
            )
            local_sink = BillingService(local_store)
            try:
                barrier.wait(timeout=30)
                return local_sink.ingest_billing_event(
                    BillingEvent(
                        provider=PROVIDER,
                        event_id=f"evt_refund_concurrent_identity_{index}",
                        event_type=BillingEventType.refund_created,
                        occurred_at=refund_occurred_at,
                        account_id=uid,
                        refund=refund,
                    )
                )
            finally:
                local_store.close()

        refund_occurred_at = _now()
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(ingest, range(8)))

        assert all(result.handled is True for result in results)
        assert all(result.action == "refund_clawback" for result in results)
        assert cm.get_balance(uid).balance == Decimal("0")

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM bursar.billing_refunds
                     WHERE provider = %s AND provider_refund_id = %s),
                    (SELECT COUNT(*) FROM bursar.billing_refund_grants AS allocation
                     JOIN bursar.billing_refunds AS refund ON refund.id = allocation.refund_id
                     WHERE refund.provider = %s AND refund.provider_refund_id = %s),
                    (SELECT COUNT(*) FROM bursar.credit_ledger_entries AS ledger
                     JOIN bursar.credit_accounts AS account ON account.id = ledger.account_id
                     WHERE account.subject_id = %s::uuid AND ledger.kind = 'refund_clawback')
                """,
                (PROVIDER, refund.provider_refund_id, PROVIDER, refund.provider_refund_id, uid),
            )
            assert cursor.fetchone() == (1, 1, 1)

    def test_cumulative_partial_refunds_round_to_six_places_and_fully_claw_back(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        _bs, cm, sink = _make_components(pg_database_url, pg_store)
        precise_config = deepcopy(PRICING_DICT)
        precise_config["commerce"]["offers"]["standard_topup"]["credits_per_unit"] = "1234.567891"
        cm.catalog.publish_and_activate(precise_config)

        uid = USER_ID2
        payment_id = "py_refund_cumulative_precision"
        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_pay_refund_cumulative_precision",
                event_type=BillingEventType.payment_succeeded,
                occurred_at=_now(),
                account_id=uid,
                payment=BillingPaymentInfo(
                    provider_payment_id=payment_id,
                    amount_minor=1000,
                    tax_minor=0,
                    currency="USD",
                    refs=ProviderRef(product_id="prod_topup", price_id=PRICE_ID_TOPUP),
                    purpose="credit_topup",
                    status="succeeded",
                ),
            )
        )
        expected_credit_amounts = [
            Decimal("151.851851"),
            Decimal("562.962958"),
            Decimal("519.753082"),
        ]
        expected_balances = [
            Decimal("1082.716040"),
            Decimal("519.753082"),
            Decimal("0.000000"),
        ]
        observed_refund_ids: list[str] = []
        for index, (amount_minor, expected_credit, expected_balance) in enumerate(
            zip((123, 456, 421), expected_credit_amounts, expected_balances, strict=True),
            start=1,
        ):
            provider_refund_id = f"refund_cumulative_precision_{index}"
            observed_refund_ids.append(provider_refund_id)
            result = sink.ingest_billing_event(
                BillingEvent(
                    provider=PROVIDER,
                    event_id=f"evt_refund_cumulative_precision_{index}",
                    event_type=BillingEventType.refund_created,
                    occurred_at=_now(),
                    account_id=uid,
                    refund=BillingRefundInfo(
                        provider_refund_id=provider_refund_id,
                        provider_payment_id=payment_id,
                        amount_minor=amount_minor,
                        currency="USD",
                        status="succeeded",
                    ),
                )
            )
            assert result.handled is True
            assert result.action == "refund_clawback"
            assert cm.get_balance(uid).balance == expected_balance

            with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
                _bind_tenant(cursor)
                cursor.execute(
                    """
                    SELECT allocation.credit_amount
                    FROM bursar.billing_refund_grants AS allocation
                    JOIN bursar.billing_refunds AS refund ON refund.id = allocation.refund_id
                    WHERE refund.provider = %s AND refund.provider_refund_id = %s
                    """,
                    (PROVIDER, provider_refund_id),
                )
                assert cursor.fetchone() == (expected_credit,)

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT COUNT(*)
                FROM bursar.credit_ledger_entries AS ledger
                JOIN bursar.credit_accounts AS account ON account.id = ledger.account_id
                WHERE account.subject_id = %s::uuid AND ledger.kind = 'refund_clawback'
                """,
                (uid,),
            )
            assert cursor.fetchone() == (3,)

    def test_pending_refund_waits_for_succeeded_transition_and_replay_is_single_clawback(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        _bs, cm, sink = _make_components(pg_database_url, pg_store)
        uid = USER_ID3
        payment_id = "py_refund_pending_then_succeeded"
        payment_occurred_at = datetime.now(UTC)
        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_pay_refund_pending_then_succeeded",
                event_type=BillingEventType.payment_succeeded,
                occurred_at=payment_occurred_at.isoformat(),
                account_id=uid,
                payment=BillingPaymentInfo(
                    provider_payment_id=payment_id,
                    amount_minor=2000,
                    tax_minor=0,
                    currency="USD",
                    refs=ProviderRef(product_id="prod_topup", price_id=PRICE_ID_TOPUP),
                    purpose="credit_topup",
                    status="succeeded",
                ),
            )
        )
        refund_id = "refund_pending_then_succeeded"
        pending_at = payment_occurred_at + timedelta(seconds=1)
        succeeded_at = payment_occurred_at + timedelta(seconds=2)
        pending = BillingEvent(
            provider=PROVIDER,
            event_id="evt_refund_pending_then_succeeded_pending",
            event_type=BillingEventType.refund_created,
            occurred_at=pending_at.isoformat(),
            account_id=uid,
            refund=BillingRefundInfo(
                provider_refund_id=refund_id,
                provider_payment_id=payment_id,
                amount_minor=1000,
                currency="USD",
                status="pending",
            ),
        )
        pending_result = sink.ingest_billing_event(pending)
        assert pending_result.handled is True
        assert pending_result.action == "refund_recorded"
        assert cm.get_balance(uid).balance == Decimal("2000")

        pending_refund = pending.refund
        assert pending_refund is not None
        succeeded_refund = pending_refund.model_copy(update={"status": "succeeded"})
        succeeded = pending.model_copy(
            update={
                "event_id": "evt_refund_pending_then_succeeded_succeeded",
                "event_type": BillingEventType.refund_updated,
                "occurred_at": succeeded_at.isoformat(),
                "refund": succeeded_refund,
            }
        )
        succeeded_result = sink.ingest_billing_event(succeeded)
        assert succeeded_result.handled is True
        assert succeeded_result.action == "refund_clawback"
        assert cm.get_balance(uid).balance == Decimal("1000")

        replay = succeeded.model_copy(
            update={
                "event_id": "evt_refund_pending_then_succeeded_replay",
                "occurred_at": (payment_occurred_at + timedelta(seconds=3)).isoformat(),
            }
        )
        replay_result = sink.ingest_billing_event(replay)
        assert replay_result.handled is True
        assert replay_result.action == "refund_clawback"
        assert cm.get_balance(uid).balance == Decimal("1000")

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT refund.status, COUNT(DISTINCT allocation.refund_id), COUNT(DISTINCT ledger.id)
                FROM bursar.billing_refunds AS refund
                LEFT JOIN bursar.billing_refund_grants AS allocation ON allocation.refund_id = refund.id
                LEFT JOIN bursar.credit_ledger_entries AS ledger ON ledger.id = allocation.ledger_entry_id
                WHERE refund.provider = %s AND refund.provider_refund_id = %s
                GROUP BY refund.status
                """,
                (PROVIDER, refund_id),
            )
            assert cursor.fetchone() == ("succeeded", 1, 1)

    def test_over_refund_event_is_rejected_without_a_second_credit_mutation(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        _bs, cm, sink = _make_components(pg_database_url, pg_store)
        uid = USER_ID3
        payment_id = "py_refund_overallocation"
        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_pay_refund_overallocation",
                event_type=BillingEventType.payment_succeeded,
                occurred_at=_now(),
                account_id=uid,
                payment=BillingPaymentInfo(
                    provider_payment_id=payment_id,
                    amount_minor=2000,
                    tax_minor=0,
                    currency="USD",
                    refs=ProviderRef(product_id="prod_topup", price_id=PRICE_ID_TOPUP),
                    purpose="credit_topup",
                    status="succeeded",
                ),
            )
        )
        first = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_refund_overallocation_1",
                event_type=BillingEventType.refund_created,
                occurred_at=_now(),
                account_id=uid,
                refund=BillingRefundInfo(
                    provider_refund_id="refund_overallocation_1",
                    provider_payment_id=payment_id,
                    amount_minor=1500,
                    currency="USD",
                    status="succeeded",
                ),
            )
        )
        second = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_refund_overallocation_2",
                event_type=BillingEventType.refund_created,
                occurred_at=_now(),
                account_id=uid,
                refund=BillingRefundInfo(
                    provider_refund_id="refund_overallocation_2",
                    provider_payment_id=payment_id,
                    amount_minor=600,
                    currency="USD",
                    status="succeeded",
                ),
            )
        )
        assert first.handled is True
        assert second.handled is False
        assert second.error is not None
        assert cm.get_balance(uid).balance == Decimal("500")

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT COUNT(*)
                FROM bursar.billing_refunds
                WHERE provider = %s AND payment_id = (
                    SELECT id FROM bursar.billing_payments
                    WHERE provider = %s AND provider_payment_id = %s
                ) AND status = 'succeeded'
                """,
                (PROVIDER, PROVIDER, payment_id),
            )
            assert cursor.fetchone() == (1,)
            cursor.execute(
                """
                SELECT COUNT(*)
                FROM bursar.credit_ledger_entries AS ledger
                JOIN bursar.credit_accounts AS account ON account.id = ledger.account_id
                WHERE account.subject_id = %s::uuid AND ledger.kind = 'refund_clawback'
                """,
                (uid,),
            )
            assert cursor.fetchone() == (1,)

    def test_subscription_pause_resume(self, pg_database_url: str, pg_store: object) -> None:
        _bs, cm, sink = _make_components(pg_database_url, pg_store)

        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_cus_pause",
                event_type=BillingEventType.customer_created,
                occurred_at=_now(),
                account_id=USER_ID2,
                customer=BillingCustomerInfo(provider_customer_id=CUSTOMER_ID2),
            )
        )
        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_sub_pause_1",
                event_type=BillingEventType.subscription_renewed,
                occurred_at=_now(),
                account_id=USER_ID2,
                customer=BillingCustomerInfo(provider_customer_id=CUSTOMER_ID2),
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=SUB_ID2,
                    status=BillingSubscriptionStatus.active,
                    refs=ProviderRef(product_id=PRODUCT_ID, price_id=PRICE_ID),
                ),
            )
        )
        assert cm.get_user_plan(USER_ID2).plan_id is not None

        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_sub_pause_2",
                event_type=BillingEventType.subscription_paused,
                occurred_at=_now(),
                account_id=USER_ID2,
                customer=BillingCustomerInfo(provider_customer_id=CUSTOMER_ID2),
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=SUB_ID2,
                ),
            )
        )
        assert cm.get_user_plan(USER_ID2).plan_id is None

        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_sub_pause_3",
                event_type=BillingEventType.subscription_resumed,
                occurred_at=_now(),
                account_id=USER_ID2,
                customer=BillingCustomerInfo(provider_customer_id=CUSTOMER_ID2),
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id=SUB_ID2,
                    status=BillingSubscriptionStatus.active,
                    refs=ProviderRef(product_id=PRODUCT_ID, price_id=PRICE_ID),
                ),
            )
        )
        assert cm.get_user_plan(USER_ID2).plan_id is not None

    def test_unknown_event_type_is_rejected_at_the_public_contract(self) -> None:
        with pytest.raises(ValueError, match="event_type"):
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_unknown",
                event_type="some.unknown.event",  # type: ignore[arg-type]
                occurred_at=_now(),
                account_id=USER_ID,
            )

    def test_duplicate_event_skips_side_effects(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, sink = _make_components(pg_database_url, pg_store)

        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_cus_dup",
                event_type=BillingEventType.customer_created,
                occurred_at=_now(),
                account_id=USER_ID,
                customer=BillingCustomerInfo(provider_customer_id="cus_dup_test"),
            )
        )
        assert bs.get_billing_customer(PROVIDER, "cus_dup_test") == USER_ID

        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_cus_dup",
                event_type=BillingEventType.customer_created,
                occurred_at=_now(),
                account_id=USER_ID2,
                customer=BillingCustomerInfo(provider_customer_id="cus_dup_test"),
            )
        )
        assert bs.get_billing_customer(PROVIDER, "cus_dup_test") == USER_ID

    def test_provider_scoped_event_id(self, pg_database_url: str, pg_store: object) -> None:
        bs, _cm, _sink = _make_components(pg_database_url, pg_store)

        c1 = bs.claim_billing_event("stripe", "evt_prov_scope", "test.event")
        assert c1.status == "claimed"

        c2 = bs.claim_billing_event("dodo", "evt_prov_scope", "test.event")
        assert c2.status == "claimed"

    def test_sync_offers_adds_new(self, pg_database_url: str, pg_store: object) -> None:
        bs, cm, _sink = _make_components(pg_database_url, pg_store)
        config = deepcopy(PRICING_DICT)
        config["commerce"]["offers"]["new_offer"] = {
            "type": "subscription",
            "display_name": "New Offer",
            "price": {"amount_minor": 1000, "currency": "USD"},
            "plan": "free",
            "billing_interval": {"unit": "month", "count": 1},
            "providers": {
                "stripe": {
                    "type": "stripe_price",
                    "price_id": "price_new_offer",
                },
            },
        }
        cm.catalog.publish_and_activate(config)
        new_offer = bs.resolve_billing_offer("stripe", product_id=None, price_id="price_new_offer")
        assert new_offer is not None
        assert new_offer.offer_key == "new_offer"

    def test_dodo_subscription_payment_without_product_uses_saved_offer(
        self, pg_database_url: str, pg_store: object
    ) -> None:
        _bs, cm, sink = _make_components(pg_database_url, pg_store)
        config = deepcopy(PRICING_DICT)
        config["commerce"]["offers"]["cycle_grant_monthly"]["providers"]["dodo"] = {
            "type": "dodo_product",
            "product_id": "dodo_cycle",
        }
        cm.catalog.publish_and_activate(config)
        created = sink.ingest_billing_event(
            BillingEvent(
                provider="dodo",
                event_id="ref-free-created",
                event_type=BillingEventType.subscription_created,
                occurred_at=_now(),
                account_id=USER_ID3,
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id="ref-free-sub",
                    status=BillingSubscriptionStatus.active,
                    refs=ProviderRef(product_id="dodo_cycle"),
                ),
            )
        )
        assert created.handled
        for index in range(2):
            paid = sink.ingest_billing_event(
                BillingEvent(
                    provider="dodo",
                    event_id=f"ref-free-event-{index}",
                    event_type=BillingEventType.payment_succeeded,
                    occurred_at=_now(),
                    account_id=USER_ID3,
                    payment=BillingPaymentInfo(
                        provider_payment_id=f"ref-free-payment-{index}",
                        amount_minor=5000,
                        tax_minor=0,
                        currency="USD",
                        purpose="subscription",
                        status="succeeded",
                    ),
                    subscription=BillingSubscriptionInfo(
                        provider_subscription_id="ref-free-sub", status=BillingSubscriptionStatus.active
                    ),
                )
            )
            assert paid.handled, paid.error
        assert cm.get_balance(USER_ID3).balance == Decimal("5000")
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM bursar.billing_credit_grants WHERE subject_id=%s AND subscription_id IS NOT NULL",
                [USER_ID3],
            )
            assert cursor.fetchone() == (2,)

    def test_cycle_grant_credits_granted(self, pg_database_url: str, pg_store: object) -> None:
        bs, cm, sink = _make_components(pg_database_url, pg_store)

        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_cus_cg1",
                event_type=BillingEventType.customer_created,
                occurred_at=_now(),
                account_id=USER_ID3,
                customer=BillingCustomerInfo(provider_customer_id=CUSTOMER_ID2),
            )
        )
        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_sub_cg1",
                event_type=BillingEventType.invoice_paid,
                invoice=BillingInvoiceInfo(
                    provider_invoice_id="invoice_evt_sub_cg1",
                    status="paid",
                    amount_paid_minor=5000,
                    amount_due_minor=5000,
                    currency="USD",
                ),
                occurred_at=_now(),
                account_id=USER_ID3,
                customer=BillingCustomerInfo(provider_customer_id=CUSTOMER_ID2),
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id="sub_cg_test",
                    status=BillingSubscriptionStatus.active,
                    period_start="2025-06-01T00:00:00Z",
                    period_end="2025-07-01T00:00:00Z",
                    refs=ProviderRef(
                        product_id="prod_cycle_grant",
                        price_id="price_cycle_grant_5000",
                    ),
                    interval="month",
                    interval_count=1,
                ),
            )
        )
        balance = cm.get_balance(USER_ID3)
        assert balance.balance == Decimal("5000")
        before = bs.get_billing_subscription(PROVIDER, "sub_cg_test")
        result = sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_sub_noncycle_update",
                event_type=BillingEventType.invoice_paid,
                occurred_at="2026-08-02T00:00:00Z",
                account_id=USER_ID3,
                invoice=BillingInvoiceInfo(
                    provider_invoice_id="invoice_noncycle_update",
                    status="paid",
                    amount_paid_minor=1000,
                    amount_due_minor=1000,
                    currency="USD",
                ),
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id="sub_cg_test",
                    cycle_payment=False,
                    status=BillingSubscriptionStatus.active,
                    period_start="2026-08-01T00:00:00Z",
                    period_end="2026-09-01T00:00:00Z",
                    refs=ProviderRef(product_id="prod_cycle_grant", price_id="price_cycle_grant_5000"),
                ),
            )
        )
        assert result.handled
        assert cm.get_balance(USER_ID3).balance == Decimal("5000")
        assert bs.get_billing_subscription(PROVIDER, "sub_cg_test") == before
        assert any(
            invoice.provider_invoice_id == "invoice_noncycle_update"
            for invoice in bs.list_billing_invoices(USER_ID3).items
        )

    @pytest.mark.parametrize("with_topup", [False, True])
    def test_cycle_grant_replace_prior(self, pg_database_url: str, pg_store: object, with_topup: bool) -> None:
        _bs, cm, sink = _make_components(pg_database_url, pg_store)
        if with_topup:
            config = deepcopy(PRICING_DICT)
            config["commerce"]["offers"]["standard_topup"]["lot_behavior"] = "merge_and_refresh"
            cm.catalog.publish_and_activate(config)

        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_cus_cg2",
                event_type=BillingEventType.customer_created,
                occurred_at=_now(),
                account_id=USER_ID4,
                customer=BillingCustomerInfo(provider_customer_id="cus_cg_replace"),
            )
        )
        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_sub_cg2a",
                event_type=BillingEventType.invoice_paid,
                invoice=BillingInvoiceInfo(
                    provider_invoice_id="invoice_evt_sub_cg2a",
                    status="paid",
                    amount_paid_minor=5000,
                    amount_due_minor=5000,
                    currency="USD",
                ),
                occurred_at=_now(),
                account_id=USER_ID4,
                customer=BillingCustomerInfo(provider_customer_id="cus_cg_replace"),
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id="sub_cg_replace",
                    status=BillingSubscriptionStatus.active,
                    period_start="2025-06-01T00:00:00Z",
                    period_end="2025-07-01T00:00:00Z",
                    refs=ProviderRef(
                        product_id="prod_cycle_grant",
                        price_id="price_cycle_grant_5000",
                    ),
                    interval="month",
                    interval_count=1,
                ),
            )
        )
        balance1 = cm.get_balance(USER_ID4)
        assert balance1.balance == Decimal("5000")

        if with_topup:
            result = sink.ingest_billing_event(
                BillingEvent(
                    provider=PROVIDER,
                    event_id="evt_cg_topup",
                    event_type=BillingEventType.payment_succeeded,
                    occurred_at=_now(),
                    account_id=USER_ID4,
                    payment=BillingPaymentInfo(
                        provider_payment_id="py_cg_topup",
                        amount_minor=1000,
                        tax_minor=0,
                        currency="USD",
                        refs=ProviderRef(price_id=PRICE_ID_TOPUP),
                        purpose="credit_topup",
                        status="succeeded",
                    ),
                )
            )
            assert result.handled
            assert cm.get_balance(USER_ID4).balance == Decimal("6000")

        # Renewal replaces the cycle credits and preserves any separate purchase.
        sink.ingest_billing_event(
            BillingEvent(
                provider=PROVIDER,
                event_id="evt_sub_cg2b",
                event_type=BillingEventType.invoice_paid,
                invoice=BillingInvoiceInfo(
                    provider_invoice_id="invoice_evt_sub_cg2b",
                    status="paid",
                    amount_paid_minor=5000,
                    amount_due_minor=5000,
                    currency="USD",
                ),
                occurred_at=_now(),
                account_id=USER_ID4,
                customer=BillingCustomerInfo(provider_customer_id="cus_cg_replace"),
                subscription=BillingSubscriptionInfo(
                    provider_subscription_id="sub_cg_replace",
                    status=BillingSubscriptionStatus.active,
                    period_start="2025-07-01T00:00:00Z",
                    period_end="2025-08-01T00:00:00Z",
                    refs=ProviderRef(
                        product_id="prod_cycle_grant",
                        price_id="price_cycle_grant_5000",
                    ),
                    interval="month",
                    interval_count=1,
                ),
            )
        )
        balance2 = cm.get_balance(USER_ID4)
        assert balance2.balance == Decimal("6000" if with_topup else "5000")


class TestDodoBillingIntegration:
    def test_full_subscription_lifecycle(self, pg_database_url: str, pg_store: object) -> None:
        bs, cm, sink = _make_components(pg_database_url, pg_store)

        # customer created — ingest directly
        sink.ingest_billing_event(
            BillingEvent(
                provider="dodo",
                event_id="dodo:customer.created:cus_dodo_lifecycle",
                event_type=BillingEventType.customer_created,
                occurred_at=_now(),
                account_id=USER_ID5,
                customer=BillingCustomerInfo(provider_customer_id="cus_dodo_lifecycle"),
            )
        )

        # The real payload has no data.id; its dates use JavaScript's date format.
        payload = {
            "subscription_id": "sub_dodo_lifecycle",
            "status": "active",
            "product_id": DODO_PRODUCT_ID,
            "payment_frequency_interval": "Month",
            "payment_frequency_count": 1,
            "previous_billing_date": "Sat Jul 18 2026 05:15:24 GMT+0000 (Coordinated Universal Time)",
            "next_billing_date": "Tue Aug 18 2026 05:15:24 GMT+0000 (Coordinated Universal Time)",
        }
        for _ in range(2):
            asyncio.run(map_dodo_event("subscription.active", payload, USER_ID5, {}, sink))

        stored = bs.get_billing_subscription("dodo", "sub_dodo_lifecycle")
        assert stored is not None
        assert stored.status == "active"
        assert stored.interval == "month"
        assert stored.interval_count == 1
        assert stored.current_period_start is not None and stored.current_period_end is not None
        assert datetime.fromisoformat(stored.current_period_start) == datetime(2026, 7, 18, 5, 15, 24, tzinfo=UTC)
        assert datetime.fromisoformat(stored.current_period_end) == datetime(2026, 8, 18, 5, 15, 24, tzinfo=UTC)

        plan = cm.get_user_plan(USER_ID5)
        assert plan.plan_id is not None
        assert plan.plan_assigned_at is not None

        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT status, attempt_count
                FROM bursar.billing_events
                WHERE provider = 'dodo' AND provider_event_id = %s
                """,
                (dodo_event_id("subscription.active", "sub_dodo_lifecycle"),),
            )
            assert cursor.fetchall() == [("completed", 1)]
            cursor.execute(
                """
                SELECT count(*)
                FROM bursar.account_plan_assignments AS assignment
                JOIN bursar.credit_accounts AS account ON account.id = assignment.account_id
                WHERE account.subject_id = %s AND account.account_kind = 'personal'
                """,
                (USER_ID5,),
            )
            assert cursor.fetchone() == (1,)

    def test_multiple_events_distinct_ids(self, pg_database_url: str, pg_store: object) -> None:
        bs, _, sink = _make_components(pg_database_url, pg_store)

        sink.ingest_billing_event(
            BillingEvent(
                provider="dodo",
                event_id="dodo:customer.created:cus_dodo_multi",
                event_type=BillingEventType.customer_created,
                occurred_at=_now(),
                account_id=USER_ID5,
                customer=BillingCustomerInfo(provider_customer_id="cus_dodo_multi"),
            )
        )

        subscription_id = "sub_dodo_multi_1"
        event_types = ("subscription.active", "subscription.renewed", "subscription.updated")
        for event_type in event_types:
            asyncio.run(
                map_dodo_event(
                    event_type,
                    {"subscription_id": subscription_id, "status": "active", "product_id": DODO_PRODUCT_ID},
                    USER_ID5,
                    {},
                    sink,
                )
            )

        assert bs.get_billing_subscription("dodo", subscription_id) is not None
        with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
            _bind_tenant(cursor)
            cursor.execute(
                """
                SELECT event.provider_event_id, event.event_type,
                       payload.envelope->'subscription'->>'providerSubscriptionId'
                FROM bursar.billing_events AS event
                JOIN bursar.billing_event_payloads AS payload ON payload.event_id = event.id
                WHERE event.provider = 'dodo' AND event.provider_event_id = ANY(%s)
                """,
                ([dodo_event_id(event_type, subscription_id) for event_type in event_types],),
            )
            assert set(cursor.fetchall()) == {
                (dodo_event_id("subscription.active", subscription_id), "subscription.created", subscription_id),
                (dodo_event_id("subscription.renewed", subscription_id), "subscription.renewed", subscription_id),
                (dodo_event_id("subscription.updated", subscription_id), "subscription.updated", subscription_id),
            }


def test_signed_dodo_failed_renewal_persists_past_due(pg_database_url: str, pg_store: object) -> None:
    """Exercise real signature verification, SDK decoding, and persisted lifecycle state."""
    import asyncio
    import json

    from dodopayments import AsyncDodoPayments
    from standardwebhooks import Webhook

    from bursar.providers.dodo.provider import DodoProvider
    from bursar.providers.types import WebhookRequest

    bs, credits, sink = _make_components(pg_database_url, pg_store)
    created = sink.ingest_billing_event(
        BillingEvent(
            provider="dodo",
            event_id="signed-renewal-subscription-created",
            event_type=BillingEventType.subscription_created,
            occurred_at="2026-01-01T00:00:00Z",
            account_id=USER_ID5,
            subscription=BillingSubscriptionInfo(
                provider_subscription_id="signed-renewal-subscription",
                status=BillingSubscriptionStatus.active,
                refs=ProviderRef(product_id=DODO_PRODUCT_ID),
            ),
        )
    )
    assert created.handled, created.error
    key = "whsec_c2VjcmV0Cg=="
    now = datetime.now(UTC)
    body = json.dumps(
        {
            "business_id": "bus_test",
            "type": "payment.failed",
            "timestamp": now.isoformat(),
            "data": {
                "payment_id": "signed-renewal-payment",
                "subscription_id": "signed-renewal-subscription",
                "total_amount": 2999,
                "currency": "USD",
                "charge_type": "renewal",
                "is_update_payment_method": False,
                "metadata": {"bursar_account_id": USER_ID5},
            },
        }
    )
    headers = {
        "webhook-id": "signed-renewal-wire",
        "webhook-timestamp": str(int(now.timestamp())),
        "webhook-signature": Webhook(key).sign("signed-renewal-wire", now, body),
    }

    async def deliver() -> None:
        client = AsyncDodoPayments(bearer_token="test", webhook_key=key, environment="test_mode")
        try:
            result = await DodoProvider(get_client=lambda: client, webhook_key=key, event_sink=sink).handle_webhook(
                WebhookRequest(raw_body=body, headers=headers)
            )
            assert result.received
        finally:
            await client.close()

    asyncio.run(deliver())
    subscription = bs.get_billing_subscription("dodo", "signed-renewal-subscription")
    assert subscription is not None
    assert subscription.status == BillingSubscriptionStatus.past_due
    payment = bs.get_billing_payment("dodo", "signed-renewal-payment")
    assert payment is not None
    assert payment.user_id == USER_ID5
    assert payment.status == "failed"

    # A subsequent signed successful renewal persists the synthetic invoice
    # relationship consumed by commerce's account-scoped invoice lookup.
    from bursar.commerce import (
        BillingDocumentInvoiceRef,
        CommerceOptions,
        CommerceResourceNotFoundError,
        CommerceService,
    )
    from bursar.providers.mock.provider import MockPaymentProvider

    class InvoiceProvider(MockPaymentProvider):
        provider = "dodo"

    success_now = datetime.now(UTC)
    success_body = json.dumps(
        {
            "business_id": "bus_test",
            "type": "payment.succeeded",
            "timestamp": success_now.isoformat(),
            "data": {
                "payment_id": "signed-paid-payment",
                "subscription_id": "signed-renewal-subscription",
                "total_amount": 2999,
                "currency": "USD",
                "charge_type": "renewal",
                "is_update_payment_method": False,
                "metadata": {"bursar_account_id": USER_ID5},
            },
        }
    )
    success_headers = {
        "webhook-id": "signed-paid-wire",
        "webhook-timestamp": str(int(success_now.timestamp())),
        "webhook-signature": Webhook(key).sign("signed-paid-wire", success_now, success_body),
    }

    async def deliver_paid_and_open_invoice() -> None:
        client = AsyncDodoPayments(bearer_token="test", webhook_key=key, environment="test_mode")
        try:
            result = await DodoProvider(get_client=lambda: client, webhook_key=key, event_sink=sink).handle_webhook(
                WebhookRequest(raw_body=success_body, headers=success_headers)
            )
            assert result.received
        finally:
            await client.close()
        provider = InvoiceProvider(event_sink=sink)
        commerce = CommerceService(
            sink,
            credits,
            CommerceOptions(provider_environment="test", providers={"dodo": lambda _context: provider}),
        )
        document = BillingDocumentInvoiceRef(
            kind="provider_invoice", provider="dodo", provider_document_id="signed-paid-payment"
        )
        assert (await commerce.get_invoice_link(USER_ID5, document)).url == "https://example.com/invoice"
        with pytest.raises(CommerceResourceNotFoundError):
            await commerce.get_invoice_link(USER_ID3, document)

    asyncio.run(deliver_paid_and_open_invoice())
    paid = bs.get_billing_payment("dodo", "signed-paid-payment")
    assert paid is not None and paid.provider_invoice_id == "signed-paid-payment"
    assert any(
        invoice.provider_invoice_id == "signed-paid-payment" for invoice in bs.list_billing_invoices(USER_ID5).items
    )

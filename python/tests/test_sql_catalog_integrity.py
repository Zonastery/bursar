"""Revisions must be usable at publication and safe to supersede before renewal."""

from uuid import uuid4

import psycopg2
import pytest
from psycopg2.extras import Json

from bursar.config import canonical_bursar_config_dict
from tests.conftest import TEST_TENANT_ID

pytestmark = pytest.mark.integration


@pytest.fixture
def catalog_cursor(pg_database_url: str):
    with psycopg2.connect(pg_database_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        yield cursor
        connection.rollback()


def _publish(cursor, document):
    cursor.execute("SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s)", (Json(document),))
    return cursor.fetchone()[0]


def _catalog():
    return canonical_bursar_config_dict(
        {
            "version": 1,
            "catalog": {"default_plan": "free"},
            "plans": {"free": {"display_name": "Free"}, "pro": {"display_name": "Pro"}},
            "credits": {"buckets": {"paid": {"priority": 1}}},
        }
    )


def test_json_plan_references_cannot_resolve_against_an_older_revision(catalog_cursor):
    cursor = catalog_cursor
    original = _publish(cursor, _catalog())
    document = _catalog()
    del document["plans"]["pro"]
    grant = {"trigger": "manual", "awards": [{"amount": "1", "bucket": "paid"}], "eligibility": {"plans": ["pro"]}}
    grant_catalog = _catalog()
    grant_catalog["credits"]["grant_programs"] = {"bonus": grant}
    grant = canonical_bursar_config_dict(grant_catalog)["credits"]["grant_programs"]["bonus"]
    for override in (
        {"catalog": document["catalog"] | {"default_plan": "pro"}},
        {"catalog": document["catalog"] | {"default_plan": "free", "subscription_end_plan": "pro"}},
        {"credits": document["credits"] | {"grant_programs": {"bonus": grant}}},
    ):
        cursor.execute("SAVEPOINT invalid_reference")
        with pytest.raises(psycopg2.errors.InvalidParameterValue, match="unknown plan"):
            _publish(cursor, document | override)
        cursor.execute("ROLLBACK TO SAVEPOINT invalid_reference")
    cursor.execute("SELECT id, status FROM bursar.catalog_revisions")
    assert cursor.fetchall() == [(original, "active")]


def test_catalog_checks_the_full_range_of_topup_quantities(catalog_cursor):
    cursor = catalog_cursor
    document = _catalog()
    pack = {
        "type": "topup",
        "display_name": "Pack",
        "bucket": "paid",
        "availability": None,
        "quantity": {"maximum": 2},
        "providers": {"stripe": {"price_id": "pack"}},
    }
    document["commerce"] = {"providers": {"stripe": {"type": "stripe"}}, "offers": {"pack": pack}}
    pack.update(price={"amount_minor": 100, "currency": "USD"}, credits_per_unit="1")
    document = canonical_bursar_config_dict(document)
    pack = document["commerce"]["offers"]["pack"]
    for price, credits in ((2**52, "1"), (100, "50000000000000")):
        pack["price"]["amount_minor"] = price
        pack["credits_per_unit"] = credits
        cursor.execute("SAVEPOINT oversized_pack")
        with pytest.raises(psycopg2.errors.InvalidParameterValue, match="invalid_catalog"):
            _publish(cursor, document)
        cursor.execute("ROLLBACK TO SAVEPOINT oversized_pack")
    pack["price"]["amount_minor"] = 2**52 - 1
    pack["credits_per_unit"] = "49999999999999.999999"
    _publish(cursor, document)
    cursor.execute("SELECT max_quantity, availability FROM bursar.catalog_topups")
    assert cursor.fetchall() == [(2, None)]


def test_calendar_and_assignment_quota_windows_are_valid_before_first_use(catalog_cursor):
    cursor = catalog_cursor
    document = _catalog()
    document["pricing"] = {"operations": {"chat": {"measures": {"calls": {"unit": "call"}}, "charge": 0}}}
    quota: dict[str, object] = {"operation": "chat", "measure": "calls", "limit": "10", "enforcement": "block"}
    document["plans"]["pro"]["quotas"] = {"calls": quota}
    quota["window"] = {"type": "calendar", "unit": "day"}
    document = canonical_bursar_config_dict(document)
    quota = document["plans"]["pro"]["quotas"]["calls"]
    for window in (
        {"type": "calendar", "unit": "day", "count": 0, "timezone": "UTC"},
        {"type": "plan_assignment", "interval": {"unit": "month", "count": -1}, "timezone": "UTC"},
        {"type": "calendar", "unit": "day", "count": 1, "timezone": "Bad/Zone"},
    ):
        quota["window"] = window
        cursor.execute("SAVEPOINT invalid_window")
        with pytest.raises(psycopg2.errors.InvalidParameterValue, match="invalid_catalog"):
            _publish(cursor, document)
        cursor.execute("ROLLBACK TO SAVEPOINT invalid_window")
    quota["window"] = {"type": "plan_assignment", "interval": {"unit": "month", "count": 1}, "timezone": "UTC"}
    _publish(cursor, document)


def test_revocation_cancels_future_changes_before_reassignment(catalog_cursor):
    cursor = catalog_cursor
    subject = str(uuid4())
    _publish(cursor, _catalog())
    cursor.execute("SELECT bursar.set_subject_plan(%s, 'free')", (subject,))
    cursor.execute("SELECT bursar.set_subject_plan(%s, 'pro', now() + interval '1 day')", (subject,))
    cursor.execute("SELECT bursar.unassign_plan(%s)", (subject,))
    cursor.execute("SELECT bursar.set_subject_plan(%s, 'free')", (subject,))
    cursor.execute("SELECT state FROM bursar.plan_assignment_changes")
    assert cursor.fetchall() == [("canceled",)]


def test_scheduled_manual_assignment_keeps_its_source(catalog_cursor):
    cursor = catalog_cursor
    subject = str(uuid4())
    _publish(cursor, _catalog())
    cursor.execute("SELECT bursar.set_subject_plan(%s, 'free')", (subject,))
    cursor.execute("SELECT bursar.set_subject_plan(%s, 'pro', now() + interval '1 day')", (subject,))
    cursor.execute("UPDATE bursar.plan_assignment_changes SET effective_at = now()")
    cursor.execute("SELECT bursar.apply_due_plan_assignment_changes()")
    assert cursor.fetchone() == (1,)
    cursor.execute("SELECT plan_key, subscription_id FROM bursar.account_plan_assignments")
    assert cursor.fetchall() == [("pro", None)]


def test_subscription_assignment_requires_an_existing_subscription(catalog_cursor):
    cursor = catalog_cursor
    _publish(cursor, _catalog())
    cursor.execute("SELECT bursar.set_subject_plan(gen_random_uuid(), 'free')")
    with pytest.raises(psycopg2.errors.ForeignKeyViolation):
        cursor.execute("UPDATE bursar.account_plan_assignments SET subscription_id = gen_random_uuid()")


def test_rolled_back_catalog_restores_manual_assignment_terms(catalog_cursor):
    cursor = catalog_cursor
    document = _catalog()
    document["commerce"] = {
        "providers": {"stripe": {"type": "stripe"}},
        "offers": {
            "monthly": {
                "type": "subscription",
                "display_name": "Monthly",
                "plan": "pro",
                "price": {"amount_minor": 100, "currency": "USD"},
                "billing_interval": {"unit": "month"},
                "providers": {"stripe": {"price_id": "monthly"}},
                "trial": None,
            }
        },
    }
    document["plans"]["pro"]["evolution"] = {"default_rollout": "next_renewal"}
    document = canonical_bursar_config_dict(document)
    original = _publish(cursor, document)
    cursor.execute(
        "SELECT bursar.assign_plan(gen_random_uuid(), id, now()) FROM bursar.catalog_plans WHERE plan_key = 'pro'"
    )
    document["plans"]["pro"]["rank"] = 2
    updated = _publish(cursor, document)
    cursor.execute("SELECT state FROM bursar.plan_assignment_changes")
    assert cursor.fetchall() == []
    cursor.execute("SELECT catalog_revision_id FROM bursar.account_plan_assignments")
    assert cursor.fetchall() == [(updated,)]
    cursor.execute("SELECT bursar.activate_catalog_revision(1)")
    cursor.execute("SELECT state FROM bursar.plan_assignment_changes")
    assert cursor.fetchall() == []
    cursor.execute("SELECT catalog_revision_id FROM bursar.account_plan_assignments")
    assert cursor.fetchall() == [(original,)]


def test_bulk_migration_preserves_assignments_already_on_target(catalog_cursor):
    cursor = catalog_cursor
    _publish(cursor, _catalog())
    for plan in ("free", "pro"):
        cursor.execute("SELECT bursar.set_subject_plan(gen_random_uuid(), %s)", (plan,))
    cursor.execute("SELECT bursar.move_plan_accounts('free', 'pro', 10)")
    assert cursor.fetchone() == (1,)
    cursor.execute("SELECT bursar.move_plan_accounts('free', 'pro', 10)")
    assert cursor.fetchone() == (0,)
    cursor.execute("SELECT plan_key, subscription_id FROM bursar.account_plan_assignments")
    assert cursor.fetchall() == [("pro", None), ("pro", None)]

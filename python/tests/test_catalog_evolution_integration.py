"""Catalog evolution against the migrated PostgreSQL baseline."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event
from time import monotonic
from uuid import uuid4

import psycopg2
import pytest
from psycopg2.extras import Json

from bursar.config import canonical_bursar_config_dict
from tests.conftest import TEST_TENANT_ID

pytestmark = pytest.mark.integration


@pytest.fixture
def db(pg_database_url):
    with psycopg2.connect(pg_database_url) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        yield cursor
        conn.rollback()


def catalog():
    return canonical_bursar_config_dict(
        {
            "version": 1,
            "catalog": {"default_plan": "free"},
            "plans": {
                "free": {"display_name": "Free", "rank": 0},
                "pro": {"display_name": "Pro", "rank": 1},
            },
            "credits": {"buckets": {"paid": {"priority": 1}}},
            "commerce": {
                "providers": {"stripe": {"type": "stripe"}},
                "offers": {
                    "monthly": {
                        "type": "subscription",
                        "display_name": "Monthly",
                        "plan": "pro",
                        "price": {"amount_minor": 100, "currency": "USD"},
                        "billing_interval": {"unit": "month"},
                        "providers": {"stripe": {"price_id": "old_price"}},
                    }
                },
            },
        }
    )


def publish(db, document, rollout=None):
    db.execute(
        "SELECT revision_id FROM bursar.publish_and_activate_catalog(1, %s, NULL, true, %s)",
        (Json(document), Json(rollout or {})),
    )
    return db.fetchone()[0]


def assign(db, subject, plan="pro"):
    db.execute("SELECT bursar.set_subject_plan(%s, %s)", (subject, plan))


def subscribe(db, subject, period="1 month", status="active"):
    db.execute(
        """
        INSERT INTO bursar.billing_subscriptions
            (subject_id, provider, provider_subscription_id, offer_id, catalog_revision_id, status,
             current_period_start, current_period_end, provider_updated_at, status_changed_at,
             entitlement_selected_at, entitled_plan_key)
        SELECT %s, 'stripe', %s, id, catalog_revision_id, %s::bursar.billing_subscription_status,
               now(), now() + %s::interval, now(), now(), now(), 'pro'
        FROM bursar.catalog_offers WHERE offer_key = 'monthly'
          AND catalog_revision_id = (SELECT id FROM bursar.catalog_revisions WHERE status = 'active')
        RETURNING id
        """,
        (subject, str(uuid4()), status, period),
    )
    sub = db.fetchone()[0]
    db.execute(
        """UPDATE bursar.account_plan_assignments SET subscription_id = %s
           WHERE account_id = (SELECT id FROM bursar.credit_accounts WHERE subject_id = %s)""",
        (sub, subject),
    )
    return sub


@pytest.mark.parametrize("strategy", ["immediate", "next_renewal", "new_assignments_only"])
def test_rollout_preview_matches_free_subscriber_and_pinned(db, strategy):
    doc = catalog()
    old = publish(db, doc)
    free, monthly, yearly, pinned = [str(uuid4()) for _ in range(4)]
    for subject in (free, monthly, yearly, pinned):
        assign(db, subject)
    subscribe(db, monthly)
    subscribe(db, yearly, "1 year", "past_due")
    db.execute("SELECT bursar.set_plan_revision_pin(%s, true)", (pinned,))
    newer = deepcopy(doc)
    newer["plans"]["pro"]["rank"] = 4
    db.execute(
        "SELECT change, accounts, affected, pinned, rollout "
        "FROM bursar.preview_catalog_rollout(%s, %s) WHERE plan_key = 'pro'",
        (Json(newer), Json({"pro": strategy})),
    )
    assert db.fetchone() == ("changed", 4, 4, 1, strategy)
    new = publish(db, newer, {"pro": strategy})
    db.execute(
        """SELECT a.subject_id, p.catalog_revision_id
           FROM bursar.account_plan_assignments p JOIN bursar.credit_accounts a ON a.id = p.account_id"""
    )
    revisions = dict(db.fetchall())
    assert revisions[pinned] == old
    assert revisions[free] == (new if strategy != "new_assignments_only" else old)
    for subject in (monthly, yearly):
        assert revisions[subject] == (new if strategy == "immediate" else old)
    db.execute("SELECT count(*) FROM bursar.plan_assignment_changes WHERE state = 'scheduled'")
    assert db.fetchone()[0] == (2 if strategy == "next_renewal" else 0)


def test_renewal_queue_tracks_active_revision_and_rollback_cancels(db):
    doc = catalog()
    original = publish(db, doc)
    subject = str(uuid4())
    assign(db, subject)
    subscribe(db, subject)
    changed = deepcopy(doc)
    changed["plans"]["pro"]["rank"] = 2
    publish(db, changed, {"pro": "next_renewal"})
    changed["plans"]["pro"]["rank"] = 3
    last = publish(db, changed, {"pro": "next_renewal"})
    db.execute("UPDATE bursar.plan_assignment_changes SET effective_at = now() WHERE state = 'scheduled'")
    db.execute("SELECT bursar.apply_due_plan_assignment_changes()")
    assert db.fetchone() == (1,)
    db.execute("SELECT catalog_revision_id FROM bursar.account_plan_assignments")
    assert db.fetchone() == (last,)
    changed["plans"]["pro"]["rank"] = 4
    publish(db, changed, {"pro": "next_renewal"})
    db.execute("SELECT bursar.activate_catalog_revision(3, %s)", (Json({"pro": "next_renewal"}),))
    db.execute("SELECT state FROM bursar.plan_assignment_changes ORDER BY id")
    assert db.fetchall() == [("applied",), ("canceled",)]
    assert original != last


def test_manual_pending_target_resolves_at_apply_and_removed_fails(db):
    doc = catalog()
    publish(db, doc)
    subject = str(uuid4())
    assign(db, subject, "free")
    db.execute("SELECT bursar.set_subject_plan(%s, 'pro', now() + interval '1 day')", (subject,))
    newer = deepcopy(doc)
    newer["plans"]["pro"]["rank"] = 7
    revision = publish(db, newer)
    db.execute("UPDATE bursar.plan_assignment_changes SET effective_at = now() WHERE state = 'scheduled'")
    db.execute("SELECT bursar.apply_due_plan_assignment_changes()")
    assert db.fetchone() == (1,)
    db.execute("SELECT plan_key, catalog_revision_id, subscription_id FROM bursar.account_plan_assignments")
    assert db.fetchone() == ("pro", revision, None)
    db.execute("SELECT bursar.set_subject_plan(%s, 'free', now() + interval '1 day')", (subject,))
    newer["catalog"]["default_plan"] = "pro"
    newer["catalog"]["subscription_end_plan"] = "pro"
    del newer["plans"]["free"]
    publish(db, newer)
    db.execute("UPDATE bursar.plan_assignment_changes SET effective_at = now() WHERE state = 'scheduled'")
    db.execute("SELECT bursar.apply_due_plan_assignment_changes()")
    assert db.fetchone() == (0,)
    db.execute("SELECT state, error_message FROM bursar.plan_assignment_changes ORDER BY id DESC LIMIT 1")
    assert db.fetchone() == ("failed", "target plan is absent from the active catalog")


def test_move_plan_batches_preserve_subscription_and_start_and_skip_pins(db):
    doc = catalog()
    publish(db, doc)
    subjects = [str(uuid4()) for _ in range(3)]
    for subject in subjects:
        assign(db, subject)
    sub = subscribe(db, subjects[0])
    db.execute("SELECT bursar.set_plan_revision_pin(%s, true)", (subjects[2],))
    db.execute("SELECT starts_at FROM bursar.account_plan_assignments WHERE subscription_id = %s", (sub,))
    start = db.fetchone()[0]
    for expected in (1, 1, 0):
        db.execute("SELECT bursar.move_plan_accounts('pro', 'free', 1)")
        assert db.fetchone() == (expected,)
    db.execute(
        "SELECT plan_key, subscription_id, starts_at FROM bursar.account_plan_assignments WHERE subscription_id = %s",
        (sub,),
    )
    assert db.fetchone() == ("free", sub, start)
    db.execute("SELECT plan_key FROM bursar.get_subject_plan(%s)", (subjects[2],))
    assert db.fetchone() == ("pro",)
    with pytest.raises(psycopg2.errors.InvalidParameterValue):
        db.execute("SELECT bursar.move_plan_accounts('missing', 'free', 1)")


def test_same_key_move_upgrades_old_terms_and_keeps_start(db):
    doc = catalog()
    original = publish(db, doc)
    subject = str(uuid4())
    assign(db, subject)
    sub = subscribe(db, subject)
    db.execute("SELECT starts_at FROM bursar.account_plan_assignments WHERE subscription_id = %s", (sub,))
    start = db.fetchone()[0]
    doc["plans"]["pro"]["rank"] = 3
    current = publish(db, doc, {"pro": "new_assignments_only"})
    db.execute("SELECT bursar.move_plan_accounts('pro', 'pro', 1)")
    assert db.fetchone() == (1,)
    db.execute("SELECT catalog_revision_id, starts_at, subscription_id FROM bursar.account_plan_assignments")
    assert db.fetchone() == (current, start, sub)
    assert current != original
    db.execute("SELECT bursar.move_plan_accounts('pro', 'pro', 1)")
    assert db.fetchone() == (0,)


def test_removed_plan_keeps_assignments_and_can_move_later(db):
    doc = catalog()
    original = publish(db, doc)
    free, subscriber = str(uuid4()), str(uuid4())
    assign(db, free)
    assign(db, subscriber)
    sub = subscribe(db, subscriber)
    removed = deepcopy(doc)
    del removed["plans"]["pro"]
    del removed["commerce"]["offers"]["monthly"]
    db.execute(
        "SELECT change, accounts, affected, pinned, rollout "
        "FROM bursar.preview_catalog_rollout(%s) WHERE plan_key = 'pro'",
        (Json(removed),),
    )
    assert db.fetchone() == ("removed", 2, 2, 0, None)
    publish(db, removed)
    db.execute("SELECT catalog_revision_id FROM bursar.account_plan_assignments ORDER BY account_id")
    assert db.fetchall() == [(original,), (original,)]
    db.execute("SELECT bursar.move_plan_accounts('pro', 'free')")
    assert db.fetchone() == (2,)
    db.execute(
        "SELECT plan_key, subscription_id FROM bursar.account_plan_assignments WHERE subscription_id = %s",
        (sub,),
    )
    assert db.fetchone() == ("free", sub)


def test_changing_or_removing_assignment_cancels_pending_manual_change(db):
    publish(db, catalog())
    subject = str(uuid4())
    assign(db, subject, "free")
    db.execute("SELECT bursar.set_subject_plan(%s, 'pro', now() + interval '1 day')", (subject,))
    assign(db, subject, "pro")
    db.execute("SELECT state FROM bursar.plan_assignment_changes")
    assert db.fetchall() == [("canceled",)]
    db.execute("SELECT bursar.set_subject_plan(%s, 'free', now() + interval '1 day')", (subject,))
    db.execute("SELECT bursar.unassign_plan(%s)", (subject,))
    db.execute("SELECT state FROM bursar.plan_assignment_changes ORDER BY id")
    assert db.fetchall() == [("canceled",), ("canceled",)]


def test_historical_offer_and_topup_identity(db):
    doc = catalog()
    doc["commerce"]["offers"]["pack"] = {
        "type": "topup",
        "display_name": "Pack",
        "bucket": "paid",
        "price": {"amount_minor": 100, "currency": "USD"},
        "credits_per_unit": "10",
        "providers": {"stripe": {"price_id": "old_pack"}},
    }
    doc = canonical_bursar_config_dict(doc)
    original = publish(db, doc)
    updated = deepcopy(doc)
    updated["commerce"]["offers"]["monthly"]["providers"]["stripe"]["price_id"] = "new_price"
    updated["commerce"]["offers"]["pack"]["providers"]["stripe"]["price_id"] = "new_pack"
    updated["commerce"]["offers"]["pack"]["credits_per_unit"] = "20"
    current = publish(db, updated)
    db.execute(
        "SELECT catalog_revision_id, offer_key FROM bursar.resolve_catalog_offer('stripe', 'price_id', 'old_price')"
    )
    assert db.fetchone() == (current, "monthly")
    db.execute(
        "SELECT catalog_revision_id, credits_per_unit "
        "FROM bursar.resolve_catalog_topup('stripe', 'price_id', 'old_pack')"
    )
    assert db.fetchone() == (original, 10)
    del updated["commerce"]["offers"]["monthly"]
    publish(db, updated)
    db.execute(
        "SELECT catalog_revision_id, offer_key FROM bursar.resolve_catalog_offer('stripe', 'price_id', 'old_price')"
    )
    assert db.fetchone() == (original, "monthly")


def test_flat_override_validation_and_product_key_error(db):
    doc = catalog()
    publish(db, doc)
    for override in ({"unknown": "immediate"}, {"pro": "invalid"}, {"plans": {"pro": "immediate"}}):
        db.execute("SAVEPOINT invalid_rollout")
        with pytest.raises(psycopg2.errors.InvalidParameterValue):
            db.execute("SELECT * FROM bursar.preview_catalog_rollout(%s, %s)", (Json(doc), Json(override)))
        db.execute("ROLLBACK TO SAVEPOINT invalid_rollout")
    renamed = deepcopy(doc)
    renamed["commerce"]["offers"]["renamed"] = renamed["commerce"]["offers"].pop("monthly")
    with pytest.raises(psycopg2.errors.UniqueViolation, match=r"old_price.*monthly.*renamed.*keep the key"):
        publish(db, renamed)


def test_effective_plan_configuration_uses_implicit_rate_card(db):
    doc = {
        "plans": {"pro": {"allowed_operations": "all"}},
        "pricing": {
            "operations": {"chat": {"measures": {}}},
            "rate_cards": {"standard": {"operations": {"chat": {"charge": 1}}}},
        },
    }
    explicit = deepcopy(doc)
    explicit["plans"]["pro"]["rate_card"] = "standard"
    db.execute(
        "SELECT bursar.effective_plan_configuration(%s, 'pro') = bursar.effective_plan_configuration(%s, 'pro')",
        (Json(doc), Json(explicit)),
    )
    assert db.fetchone() == (True,)
    changed = deepcopy(doc)
    changed["pricing"]["rate_cards"]["standard"]["operations"]["chat"]["charge"] = 2
    db.execute(
        "SELECT bursar.effective_plan_configuration(%s, 'pro') <> bursar.effective_plan_configuration(%s, 'pro')",
        (Json(doc), Json(changed)),
    )
    assert db.fetchone() == (True,)


@pytest.mark.parametrize("changed_field", ["allowance", "quota", "feature", "pricing"])
def test_preview_and_immediate_rollout_detect_effective_plan_terms(db, changed_field):
    doc = catalog()
    doc["pricing"] = {"operations": {"chat": {"measures": {"calls": {"unit": "call"}}, "charge": 0}}}
    doc["entitlements"] = {"features": {"priority": {"type": "boolean", "default": False}}}
    doc["plans"]["pro"]["allowed_operations"] = ["chat"]
    doc["plans"]["pro"]["features"] = {"priority": False}
    doc["plans"]["pro"]["credit_allowance"] = {
        "amount": "100",
        "window": {"type": "calendar", "unit": "month"},
    }
    doc["plans"]["pro"]["quotas"] = {
        "calls": {
            "operation": "chat",
            "measure": "calls",
            "limit": "10",
            "window": {"type": "calendar", "unit": "month"},
            "enforcement": "block",
        }
    }
    doc = canonical_bursar_config_dict(doc)
    publish(db, doc)
    subject = str(uuid4())
    assign(db, subject)
    newer = deepcopy(doc)
    if changed_field == "allowance":
        newer["plans"]["pro"]["credit_allowance"]["amount"] = "200"
    elif changed_field == "quota":
        newer["plans"]["pro"]["quotas"]["calls"]["limit"] = "20"
    elif changed_field == "feature":
        newer["plans"]["pro"]["features"]["priority"] = True
    else:
        newer["pricing"]["rate_cards"]["standard"]["operations"]["chat"]["charge"]["amount"] = "1"
    db.execute(
        "SELECT change, accounts, affected, pinned, rollout "
        "FROM bursar.preview_catalog_rollout(%s, %s) WHERE plan_key = 'pro'",
        (Json(newer), Json({"pro": "immediate"})),
    )
    assert db.fetchone() == ("changed", 1, 1, 0, "immediate")
    revision = publish(db, newer, {"pro": "immediate"})
    db.execute("SELECT catalog_revision_id FROM bursar.account_plan_assignments")
    assert db.fetchone() == (revision,)


def test_renewal_rollout_does_not_lock_scheduled_accounts(pg_database_url):
    with psycopg2.connect(pg_database_url) as seed, seed.cursor() as db:
        db.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        doc = catalog()
        publish(db, doc)
        subject = str(uuid4())
        assign(db, subject)
        subscribe(db, subject)
    with (
        psycopg2.connect(pg_database_url) as holding,
        holding.cursor() as locked,
        psycopg2.connect(pg_database_url) as publishing,
        publishing.cursor() as db,
    ):
        for cursor in (locked, db):
            cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        locked.execute("SELECT id FROM bursar.credit_accounts WHERE subject_id = %s FOR NO KEY UPDATE", (subject,))
        db.execute("SET LOCAL lock_timeout = '500ms'")
        doc["plans"]["pro"]["rank"] = 3
        publish(db, doc, {"pro": "next_renewal"})
        db.execute("SELECT count(*) FROM bursar.plan_assignment_changes WHERE state = 'scheduled'")
        assert db.fetchone() == (1,)


@pytest.mark.parametrize("concurrent_change", ["pin", "manual_move"])
def test_immediate_rollout_does_not_overwrite_concurrent_assignment_change(pg_database_url, concurrent_change):
    with psycopg2.connect(pg_database_url) as seed, seed.cursor() as cursor:
        cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        doc = catalog()
        old = publish(cursor, doc)
        subject = str(uuid4())
        assign(cursor, subject)

    with (
        psycopg2.connect(pg_database_url) as holding,
        holding.cursor() as locked,
        psycopg2.connect(pg_database_url) as publishing,
        publishing.cursor() as publisher,
        psycopg2.connect(pg_database_url) as observing,
        observing.cursor() as observer,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        for cursor in (locked, publisher, observer):
            cursor.execute("SELECT bursar.bind_tenant_context(%s, 'test')", (TEST_TENANT_ID,))
        locked.execute("SELECT id FROM bursar.credit_accounts WHERE subject_id = %s FOR UPDATE", (subject,))
        publisher.execute("SELECT pg_backend_pid()")
        publisher_pid = publisher.fetchone()[0]
        publisher.execute("SET LOCAL lock_timeout = '10s'")
        doc["plans"]["pro"]["rank"] = 2
        future = executor.submit(publish, publisher, doc, {"pro": "immediate"})
        deadline = monotonic() + 10
        while True:
            observer.execute("SELECT cardinality(pg_blocking_pids(%s)) > 0", (publisher_pid,))
            if observer.fetchone()[0]:
                break
            assert monotonic() < deadline, "rollout did not reach the account lock"
            Event().wait(0.01)
        if concurrent_change == "pin":
            locked.execute("SELECT bursar.set_plan_revision_pin(%s, true)", (subject,))
        else:
            assign(locked, subject, "free")
        holding.commit()
        future.result(timeout=10)
        publishing.commit()
        observer.execute(
            """SELECT a.plan_key, a.catalog_revision_id, a.catalog_revision_pinned
               FROM bursar.account_plan_assignments a
               JOIN bursar.credit_accounts account ON account.id = a.account_id
               WHERE account.subject_id = %s""",
            (subject,),
        )
        expected = ("pro", old, True) if concurrent_change == "pin" else ("free", old, False)
        assert observer.fetchone() == expected


@pytest.mark.parametrize("subscription_side", ["source", "target"])
def test_open_subscription_change_applies_by_offer_key_across_revision(db, subscription_side):
    doc = catalog()
    other = deepcopy(doc["commerce"]["offers"]["monthly"])
    other["providers"]["stripe"]["price_id"] = "target_price"
    doc["commerce"]["offers"]["target"] = other
    publish(db, doc)
    subject = str(uuid4())
    assign(db, subject)
    sub = subscribe(db, subject)
    db.execute("SELECT id FROM bursar.catalog_offers WHERE offer_key = 'target'")
    target = db.fetchone()[0]
    db.execute(
        """SELECT (change_record).id, error_code
           FROM bursar.open_subscription_change(%s, %s, now(), 'immediate', 'op', 'none', NULL, NULL)""",
        (sub, target),
    )
    change, error = db.fetchone()
    assert error is None
    doc["plans"]["pro"]["rank"] = 2
    publish(db, doc, {"pro": "new_assignments_only"})
    key = "monthly" if subscription_side == "source" else "target"
    db.execute(
        """UPDATE bursar.billing_subscriptions SET offer_id = o.id, catalog_revision_id = o.catalog_revision_id
           FROM bursar.catalog_offers o JOIN bursar.catalog_revisions r ON r.id = o.catalog_revision_id
           WHERE billing_subscriptions.id = %s AND r.status = 'active' AND o.offer_key = %s""",
        (sub, key),
    )
    db.execute("SELECT bursar.advance_subscription_change(%s, 'applied')", (change,))
    assert db.fetchone() == (True,)
    db.execute(
        """SELECT o.offer_key, r.status FROM bursar.billing_subscriptions s
           JOIN bursar.catalog_offers o ON o.id = s.offer_id
           JOIN bursar.catalog_revisions r ON r.id = s.catalog_revision_id WHERE s.id = %s""",
        (sub,),
    )
    assert db.fetchone() == ("target", "retired" if subscription_side == "source" else "active")


def test_open_subscription_change_rejects_same_key_in_new_revision(db):
    doc = catalog()
    publish(db, doc)
    subject = str(uuid4())
    assign(db, subject)
    sub = subscribe(db, subject)
    doc["plans"]["pro"]["rank"] = 2
    publish(db, doc, {"pro": "new_assignments_only"})
    db.execute(
        """SELECT o.id FROM bursar.catalog_offers o
           JOIN bursar.catalog_revisions r ON r.id = o.catalog_revision_id
           WHERE o.offer_key = 'monthly' AND r.status = 'active'"""
    )
    target = db.fetchone()[0]
    db.execute(
        """SELECT error_code FROM bursar.open_subscription_change(
           %s, %s, now(), 'immediate', 'same-key', 'none', NULL, NULL)""",
        (sub, target),
    )
    assert db.fetchone() == ("invalid_target_offer",)

-- Regression coverage for catalog plan defaults, release overrides, pins, and
-- same-plan accounting continuity. Run after bundled migrations.
BEGIN;

SELECT bursar.create_tenant(
    '00000000-0000-0000-0000-000000000777'::uuid,
    'plan-evolution-regression',
    'Plan evolution regression'
,
    'test');
SELECT set_config(
    'bursar.tenant_id',
    '00000000-0000-0000-0000-000000000777',
    false
);
SELECT set_config('bursar.provider_environment', 'test', false);

DO $$
DECLARE
    v_seeker_subject uuid := '00000000-0000-0000-0000-000000000778';
    v_new_seeker_subject uuid := '00000000-0000-0000-0000-000000000779';
    v_monk_subject uuid := '00000000-0000-0000-0000-000000000780';
    v_start timestamptz := now() - interval '5 days';
    v_renewal timestamptz := now() + interval '7 days';
    v_window_start timestamptz := date_trunc('month', now());
    v_window_end timestamptz := date_trunc('month', now()) + interval '1 month';
    v_doc jsonb := $json$
    {
      "version": 1,
      "catalog": {"default_plan": "seeker", "subscription_end_plan": "seeker", "past_due_grace": {"unit": "day", "count": 7}},
      "pricing": {
        "operations": {
          "chat": {
            "measures": {"requests": {"unit": "request"}},
            "dimensions": {}
          }
        },
        "rate_cards": {"standard": {"operations": {"chat": {"rules": [], "charge": {"type": "flat", "amount": "0"}}}}}
      },
      "credits": {
        "buckets": {"included": {"priority": 10, "expiry": {"type": "never"}}},
        "default_bucket": "included",
        "grant_programs": {}
      },
      "entitlements": {"features": {}},
      "plans": {
        "seeker": {
          "display_name": "Seeker",
          "rank": 0,
          "rate_card": "standard",
          "allowed_operations": ["chat"],
          "features": {},
          "evolution": {"default_rollout": "new_assignments_only"},
          "credit_allowance": {
            "amount": "100",
            "priority": 20,
            "window": {
              "type": "calendar",
              "unit": "month",
              "count": 1,
              "timezone": "UTC"
            }
          },
          "quotas": {
            "requests": {
              "operation": "chat",
              "measure": "requests",
              "limit": "10",
              "window": {
                "type": "calendar",
                "unit": "month",
                "count": 1,
                "timezone": "UTC"
              },
              "enforcement": "block",
              "emit_at_percent": [100]
            }
          }
        },
        "monk": {
          "display_name": "Monk",
          "rank": 1,
          "rate_card": "standard",
          "allowed_operations": "none",
          "features": {},
          "quotas": {},
          "evolution": {"default_rollout": "immediate"}
        }
      },
      "commerce": {
        "providers": {"custom": {"type": "custom", "adapter": "test"}},
        "subscription_changes": {
          "upgrade": {"effective": "immediate", "proration": "prorated", "payment_failure": "prevent_change"},
          "downgrade": {"effective": "renewal", "proration": "none", "payment_failure": "prevent_change"},
          "lateral": {"effective": "immediate", "proration": "prorated", "payment_failure": "prevent_change"},
          "cadence_change": {"effective": "renewal", "proration": "none", "payment_failure": "prevent_change"}
        },
        "offers": {
          "monk_monthly": {
            "type": "subscription",
            "display_name": "Monk monthly",
            "sort_order": 0,
            "price": {
              "amount_minor": 1000,
              "currency": "USD",
              "tax_behavior": "exclusive"
            },
            "providers": {
              "custom": {
                "type": "custom_object",
                "object_kind": "subscription",
                "external_id": "monk-monthly"
              }
            },
            "plan": "monk",
            "billing_interval": {"unit": "month", "count": 1}
          }
        }
      }
    }
    $json$::jsonb;
    v_doc_2 jsonb;
    v_doc_3 jsonb;
    v_doc_4 jsonb;
    v_revision_1 uuid;
    v_revision_2 uuid;
    v_revision_3 uuid;
    v_revision_4 uuid;
    v_revision_no_3 bigint;
    v_revision_no_4 bigint;
    v_seeker_plan_1 uuid;
    v_seeker_plan_2 uuid;
    v_seeker_plan_3 uuid;
    v_seeker_plan_4 uuid;
    v_monk_plan_1 uuid;
    v_monk_plan_4 uuid;
    v_monk_subscription uuid;
    v_account uuid;
    v_assignment record;
BEGIN
    SELECT revision_id
    INTO v_revision_1
    FROM bursar.publish_and_activate_catalog(1, v_doc, 'evolution-v1');

    SELECT id INTO v_seeker_plan_1
    FROM bursar.catalog_plans
    WHERE catalog_revision_id = v_revision_1 AND plan_key = 'seeker';
    SELECT id INTO v_monk_plan_1
    FROM bursar.catalog_plans
    WHERE catalog_revision_id = v_revision_1 AND plan_key = 'monk';

    IF NOT bursar.assign_plan(v_seeker_subject, v_seeker_plan_1, v_start)
       OR NOT bursar.assign_plan(v_monk_subject, v_monk_plan_1, v_start)
    THEN
        RAISE EXCEPTION 'initial plan assignment failed';
    END IF;
    INSERT INTO bursar.billing_subscriptions (
        subject_id, provider, provider_subscription_id, offer_id, catalog_revision_id, status,
        current_period_start, current_period_end, provider_updated_at, status_changed_at,
        entitlement_selected_at, entitled_plan_key
    )
    SELECT v_monk_subject, 'custom', 'monk-subscription', id, catalog_revision_id, 'active',
           v_start, v_renewal, now(), now(), now(), 'monk'
    FROM bursar.catalog_offers WHERE catalog_revision_id = v_revision_1 AND offer_key = 'monk_monthly'
    RETURNING id INTO v_monk_subscription;
    IF NOT bursar.assign_plan(v_monk_subject, v_monk_plan_1, v_start, v_monk_subscription) THEN
        RAISE EXCEPTION 'subscription assignment failed';
    END IF;

    SELECT id INTO v_account
    FROM bursar.credit_accounts
    WHERE subject_id = v_seeker_subject;

    IF (SELECT error_code FROM bursar.post_usage(
        v_seeker_subject, 'chat', 70, 'first-usage', 'billable',
        p_measures => '{"requests":7}'::jsonb
    )) IS NOT NULL THEN
        RAISE EXCEPTION 'initial usage failed';
    END IF;

    v_doc_2 := jsonb_set(
        jsonb_set(
            jsonb_set(
                jsonb_set(
                    v_doc,
                    '{plans,seeker,evolution,default_rollout}',
                    '"immediate"'::jsonb
                ),
                '{plans,monk,evolution,default_rollout}',
                '"next_renewal"'::jsonb
            ),
            '{plans,seeker,credit_allowance,amount}',
            '"60"'::jsonb
        ),
        '{plans,seeker,quotas,requests,limit}',
        '"6"'::jsonb
    );

    -- Exercise next-renewal adoption of an actual plan change, not just a
    -- change to rollout timing for an otherwise identical plan.
    v_doc_2 := jsonb_set(v_doc_2, '{plans,monk,rank}', '2'::jsonb);

    SELECT revision_id
    INTO v_revision_2
    FROM bursar.publish_and_activate_catalog(1, v_doc_2, 'evolution-v2');

    SELECT id INTO v_seeker_plan_2
    FROM bursar.catalog_plans
    WHERE catalog_revision_id = v_revision_2 AND plan_key = 'seeker';

    SELECT * INTO v_assignment
    FROM bursar.account_plan_assignments
    WHERE account_id = v_account;
    IF v_assignment.plan_id <> v_seeker_plan_2
       OR v_assignment.starts_at <> v_start
       OR v_assignment.subscription_id IS NOT NULL
    THEN
        RAISE EXCEPTION 'target immediate policy did not preserve assignment identity';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM bursar.allowance_windows
        WHERE account_id = v_account
          AND allowance = 60
          AND consumed = 70
    ) OR NOT EXISTS (
        SELECT 1
        FROM bursar.quota_windows
        WHERE account_id = v_account
          AND consumed = 7
    )
    THEN
        RAISE EXCEPTION 'same-plan accounting state was reset during immediate rollout';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM bursar.plan_assignment_changes AS change
        JOIN bursar.credit_accounts AS account ON account.id = change.account_id
        WHERE account.subject_id = v_monk_subject
          AND change.change_kind = 'catalog_revision'
          AND change.state = 'scheduled'
          AND change.effective_at = v_renewal
    )
    THEN
        RAISE EXCEPTION 'target next-renewal policy was not scheduled';
    END IF;

    v_doc_3 := jsonb_set(
        jsonb_set(
            v_doc_2,
            '{plans,seeker,credit_allowance,amount}',
            '"70"'::jsonb
        ),
        '{plans,seeker,quotas,requests,limit}',
        '"7"'::jsonb
    );

    SELECT revision_id, revision_no
    INTO v_revision_3, v_revision_no_3
    FROM bursar.publish_and_activate_catalog(
        1,
        v_doc_3,
        'evolution-v3',
        true,
        '{"seeker":"new_assignments_only"}'::jsonb
    );

    SELECT id INTO v_seeker_plan_3
    FROM bursar.catalog_plans
    WHERE catalog_revision_id = v_revision_3 AND plan_key = 'seeker';

    IF (SELECT plan_id FROM bursar.account_plan_assignments WHERE account_id = v_account)
       <> v_seeker_plan_2
    THEN
        RAISE EXCEPTION 'new-assignments-only changed an existing assignment';
    END IF;

    IF NOT bursar.assign_plan(
        v_seeker_subject,
        v_seeker_plan_3
    ) OR (
        SELECT plan_id
        FROM bursar.account_plan_assignments
        WHERE account_id = v_account
    ) <> v_seeker_plan_2
    OR (
        SELECT starts_at
        FROM bursar.account_plan_assignments
        WHERE account_id = v_account
    ) <> v_start
    THEN
        RAISE EXCEPTION 'same-key reprovisioning bypassed rollout policy or reset its assignment epoch';
    END IF;

    IF NOT bursar.assign_plan(
        v_new_seeker_subject,
        v_seeker_plan_3,
        now()
    )
    THEN
        RAISE EXCEPTION 'new assignment to active target failed';
    END IF;

    PERFORM bursar.activate_catalog_revision(
        v_revision_no_3,
        '{"seeker":"immediate"}'::jsonb
    );
    IF (SELECT plan_id FROM bursar.account_plan_assignments WHERE account_id = v_account)
       <> v_seeker_plan_3
    THEN
        RAISE EXCEPTION 'same-revision catch-up rollout did not migrate existing assignment';
    END IF;

    IF NOT bursar.set_plan_revision_pin(v_seeker_subject, true) THEN
        RAISE EXCEPTION 'pinning current assignment failed';
    END IF;

    v_doc_4 := jsonb_set(
        jsonb_set(
            v_doc_3,
            '{plans,seeker,credit_allowance,amount}',
            '"80"'::jsonb
        ),
        '{plans,seeker,quotas,requests,limit}',
        '"8"'::jsonb
    );

    SELECT revision_id, revision_no
    INTO v_revision_4, v_revision_no_4
    FROM bursar.publish_and_activate_catalog(1, v_doc_4, 'evolution-v4');

    SELECT id INTO v_seeker_plan_4
    FROM bursar.catalog_plans
    WHERE catalog_revision_id = v_revision_4 AND plan_key = 'seeker';
    SELECT id INTO v_monk_plan_4
    FROM bursar.catalog_plans
    WHERE catalog_revision_id = v_revision_4 AND plan_key = 'monk';

    IF (SELECT plan_id FROM bursar.account_plan_assignments WHERE account_id = v_account)
       <> v_seeker_plan_3
    THEN
        RAISE EXCEPTION 'pinned assignment moved without an explicit override';
    END IF;

    PERFORM bursar.activate_catalog_revision(
        v_revision_no_4,
        '{"seeker":"immediate"}'::jsonb
    );
    SELECT * INTO v_assignment
    FROM bursar.account_plan_assignments
    WHERE account_id = v_account;
    IF v_assignment.plan_id <> v_seeker_plan_3
       OR NOT v_assignment.catalog_revision_pinned
       OR v_assignment.starts_at <> v_start
    THEN
        RAISE EXCEPTION 'rollout moved a pinned assignment';
    END IF;
    IF NOT bursar.set_plan_revision_pin(v_seeker_subject, false) THEN
        RAISE EXCEPTION 'unpinning current assignment failed';
    END IF;
    PERFORM bursar.activate_catalog_revision(v_revision_no_4, '{"seeker":"immediate"}'::jsonb);
    SELECT * INTO v_assignment FROM bursar.account_plan_assignments WHERE account_id = v_account;
    IF v_assignment.plan_id <> v_seeker_plan_4
       OR v_assignment.catalog_revision_pinned
       OR v_assignment.starts_at <> v_start
    THEN
        RAISE EXCEPTION 'unpin and rollout did not preserve assignment epoch';
    END IF;

    UPDATE bursar.plan_assignment_changes AS change
    SET effective_at = now() - interval '1 second'
    FROM bursar.credit_accounts AS account
    WHERE account.id = change.account_id
      AND account.subject_id = v_monk_subject
      AND change.change_kind = 'catalog_revision'
      AND change.state = 'scheduled';

    PERFORM bursar.apply_due_plan_assignment_changes(100);
    SELECT assignment.* INTO v_assignment
    FROM bursar.account_plan_assignments AS assignment
    JOIN bursar.credit_accounts AS account ON account.id = assignment.account_id
    WHERE account.subject_id = v_monk_subject;
    IF v_assignment.plan_id <> v_monk_plan_4
       OR v_assignment.starts_at <> v_start
       OR v_assignment.subscription_id <> v_monk_subscription
    THEN
        RAISE EXCEPTION 'renewal rollout reset stable assignment state';
    END IF;

    PERFORM bursar.publish_and_activate_catalog(
        1,
        jsonb_set(v_doc_4, '{plans,seeker,quotas,requests,window,unit}', '"day"'::jsonb),
        'immediate-window-change', true,
        '{"seeker":"immediate"}'::jsonb
    );
    IF (SELECT consumed FROM bursar.get_subject_quota_state(v_seeker_subject, 'requests')) <> 0 THEN
        RAISE EXCEPTION 'new quota period did not start empty';
    END IF;
END
$$;

ROLLBACK;

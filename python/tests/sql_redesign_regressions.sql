-- Regression coverage for the irreversible data-model decisions in the clean-slate schema.
BEGIN;

SELECT bursar.create_tenant(
    '00000000-0000-0000-0000-000000000888'::uuid,
    'redesign-regression',
    'Redesign regression'
,
    'test');
SELECT set_config(
    'bursar.tenant_id',
    '00000000-0000-0000-0000-000000000888',
    false
);
SELECT set_config('bursar.provider_environment', 'test', false);

DO $$
DECLARE
    v_schema jsonb := bursar.catalog_document_shape_schema();
BEGIN
    IF NOT extensions.jsonschema_is_valid(v_schema::json) THEN
        RAISE EXCEPTION 'canonical catalog JSON Schema is invalid';
    END IF;

    IF NOT bursar.valid_plan_rollout('{"plans":{"pro":{"effective":"next_renewal"}}}')
       OR bursar.valid_plan_rollout('{"plans":{"pro":{"effective":"bad"}}}')
       OR bursar.valid_plan_rollout('{"unknown":true}')
    THEN
        RAISE EXCEPTION 'invalid plan rollout contract';
    END IF;

    IF NOT bursar.valid_measure_object(
        '{"input_tokens":12,"cost_usd":"0.0042"}'::jsonb
    ) OR bursar.valid_measure_object(
        '{"input_tokens":-1}'::jsonb
    ) OR bursar.valid_measure_object(
        '{"input_tokens":{"value":12}}'::jsonb
    ) THEN
        RAISE EXCEPTION 'measure map contract was not enforced';
    END IF;

    IF NOT bursar.valid_dimension_object(
        '{"provider":"openrouter","cached":false,"attempt":2}'::jsonb
    ) OR bursar.valid_dimension_object(
        '{"provider":{"name":"openrouter"}}'::jsonb
    ) THEN
        RAISE EXCEPTION 'dimension map contract was not enforced';
    END IF;

    IF bursar.valid_measure_object('{"":1}')
       OR bursar.valid_measure_object('{"cost":"NaN"}')
       OR bursar.valid_measure_object('{"cost":"Infinity"}')
       OR bursar.valid_measure_object('{"cost":null}')
       OR bursar.valid_measure_object('{"cost":true}')
       OR bursar.valid_measure_object('[]')
       OR bursar.valid_dimension_object('{"":1}')
       OR bursar.valid_dimension_object('{"cost":null}')
       OR bursar.valid_dimension_object('[]')
       OR bursar.valid_dimension_object(jsonb_build_object(repeat('x', 256), 1))
    THEN
        RAISE EXCEPTION 'invalid usage map was accepted';
    END IF;

    IF NOT bursar.matches_catalog_definitions(
        '{"amount":"10","priority":20,"window":{"type":"calendar","unit":"month"}}'::jsonb,
        'CreditAllowance'
    ) OR bursar.matches_catalog_definitions(
        '{"amount":"10","priority":20,"window":{"type":"calendar","unit":"month"},"unknown":true}'::jsonb,
        'CreditAllowance'
    ) THEN
        RAISE EXCEPTION 'credit-allowance snapshot schema was not enforced';
    END IF;

    IF NOT bursar.matches_catalog_definitions(
        '{"type":"boolean","default":true}'::jsonb,
        'BooleanFeature'
    ) THEN
        RAISE EXCEPTION 'valid catalog schema definition was rejected';
    END IF;

    IF bursar.matches_catalog_definitions(
        '{"type":"boolean","default":true,"unknown":true}'::jsonb,
        'BooleanFeature'
    ) THEN
        RAISE EXCEPTION 'unknown catalog definition property was accepted';
    END IF;

    IF NOT extensions.jsonschema_is_valid(
        bursar.entitlement_value_schema(
            '{"type":"integer","default":2,"minimum":1,"maximum":3}'::jsonb
        )
    ) OR extensions.jsonb_matches_schema(
        bursar.entitlement_value_schema(
            '{"type":"integer","default":2,"minimum":1,"maximum":3}'::jsonb
        ),
        '4'::jsonb
    ) THEN
        RAISE EXCEPTION 'dynamic entitlement JSON Schema did not enforce its bounds';
    END IF;

    IF extensions.jsonb_matches_schema(
        v_schema::json,
        '{"version":1,"credits":{},"catalog":{"activation":{"mode":"on_publish"}}}'::jsonb
    ) THEN
        RAISE EXCEPTION 'removed catalog.activation was not rejected';
    END IF;

    IF extensions.jsonb_matches_schema(
        jsonb_build_object(
            '$defs', v_schema->'$defs',
            '$ref', '#/$defs/AutoRechargeLimits'
        )::json,
        '{"max_purchases":1,"window":{"type":"calendar","unit":"month","count":1,"timezone":"UTC"},"max_charge_minor":100,"cooldown":{"unit":"hour","count":1},"max_failures":3}'::jsonb
    ) THEN
        RAISE EXCEPTION 'removed max_failures was not rejected';
    END IF;
END $$;

DO $$
BEGIN
    BEGIN
        PERFORM bursar.publish_and_activate_catalog(
            1,
            $json$
            {
              "version": 1,
              "catalog": {"default_plan": "collision"},
              "credits": {
                "buckets": {
                  "gifted": {"priority": 10},
                  "purchased": {"priority": 30}
                },
                "default_bucket": "purchased"
              },
              "plans": {
                "collision": {
                  "display_name": "Collision",
                  "credit_allowance": {
                    "amount": "50",
                    "priority": 10,
                    "window": {
                      "type": "calendar",
                      "unit": "month",
                      "count": 1,
                      "timezone": "UTC"
                    }
                  }
                }
              }
            }
            $json$::jsonb,
            'allowance-priority-collision'
        );
        RAISE EXCEPTION 'colliding allowance priority was accepted';
    EXCEPTION
        WHEN SQLSTATE '22023' THEN
            IF SQLERRM NOT LIKE '%allowance priority%bucket priority%' THEN
                RAISE;
            END IF;
    END;
END $$;

DO $$
DECLARE
    v_revision uuid;
    v_plan uuid;
    v_direct_subject uuid := '00000000-0000-0000-0000-000000000124';
    v_lease_subject uuid := '00000000-0000-0000-0000-000000000125';
    v_zero_subject uuid := '00000000-0000-0000-0000-000000000126';
    v_charge record;
    v_lease record;
    v_settlement record;
    v_receipt record;
    v_gifted_consumed numeric;
    v_purchased_consumed numeric;
BEGIN
    SELECT revision_id
    INTO v_revision
    FROM bursar.publish_and_activate_catalog(
        1,
        $json$
        {
          "version": 1,
          "catalog": {"default_plan": "ordered"},
          "pricing": {
            "operations": {"chat": {"measures": {"calls": {"unit": "call"}}}},
            "rate_cards": {"standard": {"operations": {"chat": {
              "unmatched": {"action": "charge", "charge": {"type": "per_unit", "measure": "calls", "rate": "1"}}
            }}}}
          },
          "credits": {
            "buckets": {
              "gifted": {"priority": 10},
              "purchased": {"priority": 30}
            },
            "default_bucket": "purchased"
          },
          "plans": {
            "ordered": {
              "display_name": "Ordered",
              "rate_card": "standard",
              "allowed_operations": ["chat"],
              "credit_allowance": {
                "amount": "50",
                "priority": 20,
                "window": {
                  "type": "calendar",
                  "unit": "month",
                  "count": 1,
                  "timezone": "UTC"
                }
              }
            }
          }
        }
        $json$::jsonb,
        'ordered-allowance'
    );

    SELECT id
    INTO v_plan
    FROM bursar.catalog_plans
    WHERE catalog_revision_id = v_revision
      AND plan_key = 'ordered';

    PERFORM bursar.assign_plan(v_direct_subject, v_plan, now(), NULL);
    PERFORM bursar.post_credit(
        v_direct_subject,
        'grant',
        30,
        'seed',
        'ordered-direct-gifted',
        '{}'::jsonb,
        'gifted',
        v_revision
    );
    PERFORM bursar.post_credit(
        v_direct_subject,
        'purchase',
        40,
        'seed',
        'ordered-direct-purchased',
        '{}'::jsonb,
        'purchased',
        v_revision
    );

    SELECT *
    INTO v_charge
    FROM bursar.post_usage(
        v_direct_subject,
        'chat',
        60,
        'ordered-direct-charge-1',
        'billable'
    );

    IF v_charge.error_code IS NOT NULL
       OR v_charge.charged <> 30
       OR v_charge.allowance_covered <> 30
    THEN
        RAISE EXCEPTION
            'direct charge did not apply gifted -> allowance: %',
            row_to_json(v_charge);
    END IF;

    SELECT
        COALESCE(sum(consumed) FILTER (WHERE bucket_key = 'gifted'), 0),
        COALESCE(sum(consumed) FILTER (WHERE bucket_key = 'purchased'), 0)
    INTO v_gifted_consumed, v_purchased_consumed
    FROM bursar.credit_lots
    WHERE account_id = bursar.account_for_subject(v_direct_subject);

    IF v_gifted_consumed <> 30 OR v_purchased_consumed <> 0 THEN
        RAISE EXCEPTION
            'direct charge consumed the wrong buckets: gifted %, purchased %',
            v_gifted_consumed,
            v_purchased_consumed;
    END IF;

    SELECT *
    INTO v_charge
    FROM bursar.post_usage(
        v_direct_subject,
        'chat',
        40,
        'ordered-direct-charge-2',
        'billable'
    );

    IF v_charge.error_code IS NOT NULL
       OR v_charge.charged <> 20
       OR v_charge.allowance_covered <> 20
    THEN
        RAISE EXCEPTION
            'direct charge did not apply allowance -> purchased: %',
            row_to_json(v_charge);
    END IF;

    SELECT COALESCE(sum(consumed), 0)
    INTO v_purchased_consumed
    FROM bursar.credit_lots
    WHERE account_id = bursar.account_for_subject(v_direct_subject)
      AND bucket_key = 'purchased';

    IF v_purchased_consumed <> 20 THEN
        RAISE EXCEPTION
            'direct charge did not consume purchased credits last: %',
            v_purchased_consumed;
    END IF;

    -- Receipt-priced work may have tokens at admission but zero quoted cost.
    PERFORM bursar.assign_plan(v_zero_subject, v_plan, now(), NULL);
    PERFORM bursar.post_credit(v_zero_subject, 'purchase', 40, 'seed',
        'zero-estimate-purchase', '{}'::jsonb, 'purchased', v_revision);
    SELECT * INTO v_lease FROM bursar.create_lease_for_operation(
        v_zero_subject, 'chat', 0, 'zero-estimate-create');
    IF v_lease.error_code IS NOT NULL OR (SELECT allowance_window_id IS NULL
        FROM bursar.credit_leases WHERE id = v_lease.lease_id) THEN
        RAISE EXCEPTION 'zero estimate failed to pin allowance: %', row_to_json(v_lease);
    END IF;
    SELECT * INTO v_settlement FROM bursar.settle_lease(
        v_zero_subject, v_lease.lease_id, 20, 'zero-estimate-settle');
    SELECT * INTO v_charge FROM bursar.credit_usage_charges
    WHERE idempotency_key = 'zero-estimate-settle'
      AND account_id = bursar.account_for_subject(v_zero_subject);
    SELECT * INTO v_receipt FROM bursar.get_operation_receipt(v_zero_subject, 'zero-estimate-create', 'lease');
    IF v_receipt.requested <> 20 OR v_receipt.charged <> 0
       OR v_receipt.allowance_amount <> 20 OR v_receipt.status <> 'settled' THEN
        RAISE EXCEPTION 'settled lease receipt has incorrect totals: %', row_to_json(v_receipt);
    END IF;
    IF v_settlement.error_code IS NOT NULL OR v_charge.allowance_covered <> 20
       OR v_charge.charged <> 0 THEN
        RAISE EXCEPTION 'zero estimate settlement missed allowance: %', row_to_json(v_charge);
    END IF;

    PERFORM bursar.assign_plan(v_lease_subject, v_plan, now(), NULL);
    PERFORM bursar.post_credit(
        v_lease_subject,
        'grant',
        30,
        'seed',
        'ordered-lease-gifted',
        '{}'::jsonb,
        'gifted',
        v_revision
    );
    PERFORM bursar.post_credit(
        v_lease_subject,
        'purchase',
        40,
        'seed',
        'ordered-lease-purchased',
        '{}'::jsonb,
        'purchased',
        v_revision
    );

    SELECT *
    INTO v_lease
    FROM bursar.create_lease_for_operation(
        v_lease_subject,
        'chat',
        60,
        'ordered-lease-create'
    );

    IF v_lease.error_code IS NOT NULL
       OR (
           SELECT reserved_allowance
           FROM bursar.credit_leases
           WHERE id = v_lease.lease_id
       ) <> 30
    THEN
        RAISE EXCEPTION
            'lease did not reserve allowance after gifted credit: %',
            row_to_json(v_lease);
    END IF;

    SELECT *
    INTO v_settlement
    FROM bursar.settle_lease(
        v_lease_subject,
        v_lease.lease_id,
        60,
        'ordered-lease-settle'
    );

    SELECT *
    INTO v_charge
    FROM bursar.credit_usage_charges
    WHERE idempotency_key = 'ordered-lease-settle'
      AND account_id = bursar.account_for_subject(v_lease_subject);

    IF v_settlement.error_code IS NOT NULL
       OR v_charge.charged <> 30
       OR v_charge.allowance_covered <> 30
    THEN
        RAISE EXCEPTION
            'lease settlement did not preserve source ordering: settlement %, charge %',
            row_to_json(v_settlement),
            row_to_json(v_charge);
    END IF;

    SELECT
        COALESCE(sum(consumed) FILTER (WHERE bucket_key = 'gifted'), 0),
        COALESCE(sum(consumed) FILTER (WHERE bucket_key = 'purchased'), 0)
    INTO v_gifted_consumed, v_purchased_consumed
    FROM bursar.credit_lots
    WHERE account_id = bursar.account_for_subject(v_lease_subject);

    IF v_gifted_consumed <> 30 OR v_purchased_consumed <> 0 THEN
        RAISE EXCEPTION
            'lease settlement consumed the wrong buckets: gifted %, purchased %',
            v_gifted_consumed,
            v_purchased_consumed;
    END IF;
END $$;

DO $$
DECLARE
    v_revision uuid;
    v_plan uuid;
    v_subject uuid := '00000000-0000-0000-0000-000000000126';
    v_charge record;
    v_gifted_consumed numeric;
BEGIN
    SELECT revision_id
    INTO v_revision
    FROM bursar.publish_and_activate_catalog(
        1,
        $json$
        {
          "version": 1,
          "catalog": {"default_plan": "priority_first"},
          "pricing": {
            "operations": {"chat": {"measures": {"calls": {"unit": "call"}}}},
            "rate_cards": {"standard": {"operations": {"chat": {
              "unmatched": {"action": "charge", "charge": {"type": "per_unit", "measure": "calls", "rate": "1"}}
            }}}}
          },
          "credits": {
            "buckets": {
              "gifted": {"priority": 10},
              "purchased": {"priority": 30}
            },
            "default_bucket": "purchased"
          },
          "plans": {
            "priority_first": {
              "display_name": "Priority first",
              "rate_card": "standard",
              "allowed_operations": ["chat"],
              "credit_allowance": {
                "amount": "50",
                "priority": 5,
                "window": {
                  "type": "calendar",
                  "unit": "month",
                  "count": 1,
                  "timezone": "UTC"
                }
              }
            }
          }
        }
        $json$::jsonb,
        'explicit-allowance-order'
    );

    SELECT id
    INTO v_plan
    FROM bursar.catalog_plans
    WHERE catalog_revision_id = v_revision
      AND plan_key = 'priority_first';

    PERFORM bursar.assign_plan(v_subject, v_plan, now(), NULL);
    PERFORM bursar.post_credit(
        v_subject,
        'grant',
        20,
        'seed',
        'priority-order-gifted',
        '{}'::jsonb,
        'gifted',
        v_revision
    );

    SELECT *
    INTO v_charge
    FROM bursar.post_usage(
        v_subject,
        'chat',
        20,
        'priority-order-charge',
        'billable'
    );

    SELECT COALESCE(sum(consumed), 0)
    INTO v_gifted_consumed
    FROM bursar.credit_lots
    WHERE account_id = bursar.account_for_subject(v_subject)
      AND bucket_key = 'gifted';

    IF v_charge.error_code IS NOT NULL
       OR v_charge.allowance_covered <> 20
       OR v_gifted_consumed <> 0
    THEN
        RAISE EXCEPTION
            'explicit allowance priority was not enforced';
    END IF;
END $$;

DO $$
DECLARE
    v_revision uuid;
    v_subject uuid := '00000000-0000-0000-0000-000000000123';
    v_entry uuid;
BEGIN
    SELECT revision_id INTO v_revision FROM bursar.publish_and_activate_catalog(
        1,
        '{"version":1,"catalog":{"default_plan":"p"},"pricing":{"operations":{"chat":{"measures":{"tokens":{"unit":"token"}},"dimensions":{}}},"rate_cards":{"standard":{"operations":{"chat":{"rules":[],"unmatched":{"action":"charge","charge":{"type":"per_unit","measure":"tokens","rate":"1"}}}}}}},"credits":{"buckets":{"expiring":{"priority":10,"expiry":{"type":"after_grant","interval":{"unit":"month","count":2},"timezone":"Asia/Kolkata"}}},"default_bucket":"expiring"},"plans":{"p":{"display_name":"P","rate_card":"standard","credit_allowance":{"amount":"3","priority":5,"window":{"type":"plan_assignment","interval":{"unit":"month","count":1},"timezone":"Asia/Kolkata"}}}},"commerce":{"providers":{"stripe":{"type":"stripe"},"vendor":{"type":"custom","adapter":"tests.vendor"}},"offers":{"o":{"type":"subscription","display_name":"O","price":{"amount_minor":1000,"currency":"USD"},"providers":{"stripe":{"type":"stripe_price","price_id":"price_1"}},"plan":"p","billing_interval":{"unit":"year","count":1}},"pack":{"type":"topup","display_name":"Pack","price":{"amount_minor":1000,"currency":"USD"},"providers":{"vendor":{"type":"custom_object","object_kind":"one_time","external_id":"pack_1"}},"credits_per_unit":"10","bucket":"expiring","quantity":{"minimum":1,"maximum":3,"default":2}}},"auto_recharge":{"eligible_topups":["pack"],"balance_below":{"minimum":"0","maximum":"2","default":"2"},"rearm_above":"3","quantity":{"minimum":1,"maximum":3,"default":2},"limits":{"max_purchases":3,"window":{"type":"calendar","unit":"month","count":1,"timezone":"UTC"},"max_charge_minor":10000,"cooldown":{"unit":"hour","count":1},"max_consecutive_failures":3}}}}'::jsonb,
        'regression'
    );
    IF NOT EXISTS (
        SELECT 1 FROM bursar.catalog_buckets
        WHERE catalog_revision_id = v_revision AND bucket_key = 'expiring'
          AND expiry_policy = '{"type":"after_grant","interval":{"unit":"month","count":2},"timezone":"Asia/Kolkata"}'::jsonb
    ) THEN
        RAISE EXCEPTION 'raw YAML bucket period was not projected';
    END IF;
  IF NOT EXISTS (SELECT 1 FROM bursar.catalog_plans WHERE catalog_revision_id=v_revision AND credit_allowance_reset_anchor='plan_assignment') THEN
        RAISE EXCEPTION 'included-credit period was not projected';
    END IF;
  IF NOT EXISTS (SELECT 1 FROM bursar.catalog_provider_refs WHERE catalog_revision_id=v_revision AND lookup_type='one_time') THEN
    RAISE EXCEPTION 'typed custom provider reference was not projected';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM bursar.catalog_auto_recharge_policies WHERE catalog_revision_id=v_revision AND quantity=2 AND max_purchases=3) THEN
        RAISE EXCEPTION 'auto-recharge policy was not projected';
    END IF;

    SELECT entry_id INTO v_entry FROM bursar.post_credit(v_subject,'grant',5,'grant','digest-1','{"source":"a"}'::jsonb,'expiring',v_revision);
    IF v_entry IS NULL OR (SELECT expires_at FROM bursar.credit_lots WHERE source_entry_id=v_entry) IS NULL THEN
        RAISE EXCEPTION 'rolling bucket expiry was not derived';
    END IF;
    IF (SELECT error_code FROM bursar.post_credit(v_subject,'grant',5,'grant','digest-1','{"source":"b"}'::jsonb,'expiring',v_revision)) <> 'idempotency_conflict' THEN
        RAISE EXCEPTION 'request digest conflict was not detected';
    END IF;
END $$;

DO $$
DECLARE
    v_subject uuid := '00000000-0000-0000-0000-000000000127';
    v_plan uuid;
    v_result record;
BEGIN
    PERFORM bursar.publish_and_activate_catalog(
        1,
        '{"version":1,"catalog":{"default_plan":"metered"},"pricing":{"operations":{"chat":{"measures":{"calls":{"unit":"call"}},"dimensions":{}}},"rate_cards":{"standard":{"operations":{"chat":{"rules":[],"unmatched":{"action":"charge","charge":{"type":"per_unit","measure":"calls","rate":"1"}}}}}}},"credits":{"buckets":{"default":{"priority":10,"expiry":{"type":"never"}}},"default_bucket":"default"},"plans":{"metered":{"display_name":"Metered","rate_card":"standard","allowed_operations":["chat"],"credit_allowance":{"amount":"3","priority":5,"window":{"type":"calendar","unit":"month","count":1,"timezone":"UTC"}},"quotas":{"chat":{"operation":"chat","measure":"calls","limit":"1","window":{"type":"calendar","unit":"month","count":1,"timezone":"UTC"},"enforcement":"block"}}}}}'::jsonb,
        'atomic-policy'
    );
    SELECT id INTO v_plan FROM bursar.catalog_plans WHERE plan_key='metered' AND catalog_revision_id=(SELECT id FROM bursar.catalog_revisions WHERE status='active');
    PERFORM bursar.assign_plan(v_subject,v_plan,now(),NULL);
    SELECT * INTO v_result
    FROM bursar.post_usage(
        v_subject,
        'chat',
        2,
        'policy-charge-1',
        'billable',
        p_measures => '{"calls":1}'::jsonb
    );
    IF v_result.allowance_covered <> 2 OR v_result.error_code IS NOT NULL THEN
        RAISE EXCEPTION 'included allowance was not consumed atomically';
    END IF;
    SELECT * INTO v_result FROM bursar.post_usage(
        v_subject, 'chat', 2, 'policy-charge-1', 'record_only', p_measures => '{"calls":1}'::jsonb
    );
    IF v_result.error_code IS DISTINCT FROM 'idempotency_conflict' THEN
        RAISE EXCEPTION 'billable key reused for record-only usage';
    END IF;
    SELECT * INTO v_result
    FROM bursar.post_usage(
        v_subject,
        'chat',
        1,
        'policy-charge-2',
        'billable',
        p_measures => '{"calls":1}'::jsonb
    );
    IF v_result.error_code <> 'quota_exceeded' THEN
        RAISE EXCEPTION 'plan quota was not enforced atomically';
    END IF;
END $$;

DO $$
DECLARE
    v_subject uuid := '00000000-0000-0000-0000-000000000128';
    v_result record;
BEGIN
    SELECT *
    INTO v_result
    FROM bursar.charge_usage(
        v_subject,
        'chat',
        0,
        'normalized-null-metadata',
        p_metadata => NULL
    );
    IF v_result.error_code IS NOT NULL OR v_result.replayed THEN
        RAISE EXCEPTION 'initial null-metadata charge failed: %', row_to_json(v_result);
    END IF;

    SELECT *
    INTO v_result
    FROM bursar.charge_usage(
        v_subject,
        'chat',
        0,
        'normalized-null-metadata',
        p_metadata => '{}'::jsonb
    );
    IF v_result.error_code IS NOT NULL OR NOT v_result.replayed THEN
        RAISE EXCEPTION 'normalized null metadata did not replay: %', row_to_json(v_result);
    END IF;

    SELECT * INTO v_result FROM bursar.post_usage(v_subject, 'chat', 0, 'usage-mode', NULL);
    IF v_result.error_code IS DISTINCT FROM 'invalid_request' THEN
        RAISE EXCEPTION 'post_usage accepted a missing billing disposition';
    END IF;
    SELECT * INTO v_result FROM bursar.post_usage(v_subject, 'chat', 0, 'usage-mode', 'record_only');
    IF v_result.error_code IS NOT NULL OR v_result.replayed OR v_result.ledger_entry_id IS NOT NULL
       OR v_result.charged <> 0 OR v_result.allowance_covered <> 0 THEN
        RAISE EXCEPTION 'record-only usage failed or debited credits';
    END IF;
    SELECT * INTO v_result FROM bursar.post_usage(v_subject, 'chat', 0, 'usage-mode', 'billable');
    IF v_result.error_code IS DISTINCT FROM 'idempotency_conflict' THEN
        RAISE EXCEPTION 'record-only key reused for billable usage';
    END IF;

    SELECT *
    INTO v_result
    FROM bursar.post_usage(
        v_subject,
        'chat',
        0,
        'oversized-record-model',
        'record_only',
        p_model => repeat('m', 256)
    );
    IF v_result.error_code <> 'invalid_request' THEN
        RAISE EXCEPTION 'record-only post_usage accepted an oversized model';
    END IF;

    SELECT *
    INTO v_result
    FROM bursar.post_usage(
        v_subject,
        'chat',
        0,
        'oversized-charge-feature',
        'billable',
        p_feature => repeat('f', 256)
    );
    IF v_result.error_code <> 'invalid_request' THEN
        RAISE EXCEPTION 'billable post_usage accepted an oversized feature';
    END IF;

    SELECT *
    INTO v_result
    FROM bursar.create_lease_for_operation(
        v_subject,
        'chat',
        0,
        'oversized-lease-feature',
        p_feature => repeat('f', 256)
    );
    IF v_result.error_code <> 'invalid_request' THEN
        RAISE EXCEPTION 'create_lease accepted an oversized feature';
    END IF;

    SELECT *
    INTO v_result
    FROM bursar.settle_lease(
        v_subject,
        '00000000-0000-0000-0000-000000000001',
        0,
        'oversized-settlement-region',
        p_region => repeat('r', 256)
    );
    IF v_result.error_code <> 'invalid_request' THEN
        RAISE EXCEPTION 'settle_lease accepted an oversized region';
    END IF;
END $$;

-- Exact retries are resolved from immutable caller input before current plan
-- policy or due-expiry work. Targeted lot retries likewise resolve before the
-- lot's now-consumed availability is revalidated.
DO $$
DECLARE
    v_doc jsonb := $json$
    {
      "version": 1,
      "catalog": {"default_plan": "prepaid"},
      "credits": {
        "buckets": {"default": {"priority": 10}},
        "default_bucket": "default",
        "policies": {
          "prepaid": {"type": "prepaid"},
          "line": {"type": "credit_line", "limit": "20"}
        }
      },
      "plans": {
        "prepaid": {
          "display_name": "Prepaid",
          "credit_policy": "prepaid"
        },
        "line": {
          "display_name": "Credit line",
          "credit_policy": "line"
        }
      }
    }
    $json$::jsonb;
    v_doc_2 jsonb;
    v_revision_1 uuid;
    v_revision_2 uuid;
    v_prepaid_plan uuid;
    v_line_plan uuid;
    v_policy_subject uuid := '00000000-0000-0000-0000-000000000140';
    v_expiry_subject uuid := '00000000-0000-0000-0000-000000000141';
    v_lot_subject uuid := '00000000-0000-0000-0000-000000000142';
    v_revoke_subject uuid := '00000000-0000-0000-0000-000000009843';
    v_first record;
    v_replay record;
    v_expiring_entry uuid;
    v_expiring_lot uuid;
    v_explicit_expiry timestamptz := now() + interval '1 day';
    v_lot uuid;
    v_first_revoke uuid;
    v_second_revoke uuid;
    v_usage_entry uuid;
    v_revoke_result record;
BEGIN
    SELECT revision_id
    INTO v_revision_1
    FROM bursar.publish_and_activate_catalog(
        1,
        v_doc,
        'idempotency-ordering-v1'
    );

    SELECT id
    INTO v_prepaid_plan
    FROM bursar.catalog_plans
    WHERE catalog_revision_id = v_revision_1
      AND plan_key = 'prepaid';

    SELECT id
    INTO v_line_plan
    FROM bursar.catalog_plans
    WHERE catalog_revision_id = v_revision_1
      AND plan_key = 'line';

    PERFORM bursar.assign_plan(
        v_policy_subject,
        v_prepaid_plan,
        now(),
        NULL
    );
    PERFORM bursar.post_credit(
        v_policy_subject,
        'grant',
        10,
        'policy-retry-seed',
        'policy-retry-seed'
    );

    SELECT *
    INTO v_first
    FROM bursar.post_credit(
        v_policy_subject,
        'usage',
        -1,
        'policy-retry-debit',
        'policy-retry-debit'
    );

    PERFORM bursar.assign_plan(
        v_policy_subject,
        v_line_plan,
        now(),
        NULL
    );

    SELECT *
    INTO v_replay
    FROM bursar.post_credit(
        v_policy_subject,
        'usage',
        -1,
        'policy-retry-debit',
        'policy-retry-debit'
    );

    IF v_first.error_code IS NOT NULL
       OR v_replay.error_code IS NOT NULL
       OR NOT v_replay.replayed
       OR v_replay.entry_id <> v_first.entry_id
    THEN
        RAISE EXCEPTION
            'post_credit did not replay before mutable plan policy: % / %',
            row_to_json(v_first),
            row_to_json(v_replay);
    END IF;

    SELECT entry_id
    INTO v_expiring_entry
    FROM bursar.post_credit(
        v_expiry_subject,
        'grant',
        5,
        'expiry-retry-grant',
        'expiry-retry-grant',
        p_expires_at => v_explicit_expiry
    );

    SELECT id
    INTO v_expiring_lot
    FROM bursar.credit_lots
    WHERE source_entry_id = v_expiring_entry;

    PERFORM set_config('bursar.mutation_context', 'internal', true);
    UPDATE bursar.credit_lots
    SET expires_at = now() - interval '1 second'
    WHERE id = v_expiring_lot;

    SELECT *
    INTO v_replay
    FROM bursar.post_credit(
        v_expiry_subject,
        'grant',
        5,
        'expiry-retry-grant',
        'expiry-retry-grant',
        p_expires_at => v_explicit_expiry
    );

    IF v_replay.error_code IS NOT NULL
       OR NOT v_replay.replayed
       OR v_replay.entry_id <> v_expiring_entry
       OR EXISTS (
           SELECT 1
           FROM bursar.credit_ledger_entries
           WHERE account_id = bursar.account_for_subject(v_expiry_subject)
             AND kind = 'expiry'
       )
       OR (
           SELECT consumed
           FROM bursar.credit_lots
           WHERE id = v_expiring_lot
       ) <> 0
    THEN
        RAISE EXCEPTION
            'post_credit retry performed expiry work before replay';
    END IF;

    PERFORM bursar.post_credit(
        v_lot_subject,
        'grant',
        4,
        'targeted-retry-seed',
        'targeted-retry-seed'
    );
    SELECT id
    INTO v_lot
    FROM bursar.credit_lots
    WHERE account_id = bursar.account_for_subject(v_lot_subject)
      AND consumed = 0
    ORDER BY created_at, id
    LIMIT 1;

    v_first_revoke := bursar.targeted_lot_debit(v_lot, 'revocation', 4, 'targeted-retry-revoke');
    v_second_revoke := bursar.targeted_lot_debit(v_lot, 'revocation', 4, 'targeted-retry-revoke');

    IF v_first_revoke IS NULL
       OR v_second_revoke IS DISTINCT FROM v_first_revoke
       OR (
           SELECT count(*)
           FROM bursar.credit_ledger_entries
           WHERE account_id = bursar.account_for_subject(v_lot_subject)
             AND idempotency_key = 'targeted-retry-revoke'
       ) <> 1
    THEN
        RAISE EXCEPTION 'targeted lot debit was not exactly replayable';
    END IF;

    -- A refund can restore a lot after an operation-wide revocation. A later
    -- revocation must debit that restored balance, even when its amount matches
    -- the earlier revocation's amount.
    PERFORM bursar.post_credit(
        v_revoke_subject, 'grant', 8, 'revocable-grant', 'revoke-seed'
    );
    SELECT entry_id INTO v_usage_entry
    FROM bursar.post_credit(
        v_revoke_subject, 'usage', -4, 'usage', 'revoke-usage'
    );
    SELECT * INTO v_revoke_result
    FROM bursar.revoke_subject_credits_by_operation(v_revoke_subject, 'revocable-grant');
    IF v_usage_entry IS NULL OR v_revoke_result.error_code IS NOT NULL
       OR v_revoke_result.revoked <> 4 OR v_revoke_result.balance_after <> 0 THEN
        RAISE EXCEPTION 'initial operation revocation failed: %', row_to_json(v_revoke_result);
    END IF;
    PERFORM bursar.refund_credit_by_entry(v_usage_entry, 4, 'revoke-refund');
    SELECT * INTO v_revoke_result
    FROM bursar.revoke_subject_credits_by_operation(v_revoke_subject, 'revocable-grant');
    IF v_revoke_result.error_code IS NOT NULL OR v_revoke_result.revoked <> 4
       OR v_revoke_result.balance_after <> 0 THEN
        RAISE EXCEPTION 'restored lot was not revoked: %', row_to_json(v_revoke_result);
    END IF;

    v_doc_2 := jsonb_set(
        v_doc,
        '{plans,prepaid,display_name}',
        '"Prepaid v2"'::jsonb
    );
    SELECT revision_id
    INTO v_revision_2
    FROM bursar.publish_and_activate_catalog(
        1,
        v_doc_2,
        'idempotency-ordering-v2',
        false
    );

    BEGIN
        PERFORM bursar.expiry_policy_at(
            v_policy_subject,
            v_revision_2,
            '{
              "type":"end_of_window",
              "window":{
                "type":"plan_assignment",
                "interval":{"unit":"month","count":1},
                "timezone":"UTC"
              }
            }'::jsonb,
            now(),
            NULL
        );
        RAISE EXCEPTION
            'expiry policy crossed catalog revisions to find an assignment';
    EXCEPTION
        WHEN invalid_parameter_value THEN
            IF SQLERRM NOT LIKE '%plan assignment required%' THEN
                RAISE;
            END IF;
    END;
END
$$;

-- PostgreSQL orders NaN above every finite numeric, so relational checks alone
-- can accept non-finite upper/rearm values. The financial projection must
-- reject every such value at its table boundary.
DO $$
DECLARE
    v_policy bursar.catalog_auto_recharge_policies;
    v_case integer;
    v_nonfinite numeric;
BEGIN
    SELECT policy.*
    INTO v_policy
    FROM bursar.catalog_auto_recharge_policies AS policy
    ORDER BY policy.catalog_revision_id DESC
    LIMIT 1;

    IF v_policy.catalog_revision_id IS NULL THEN
        RAISE EXCEPTION 'auto-recharge fixture policy is missing';
    END IF;

    FOR v_case IN 1..4 LOOP
        v_nonfinite := CASE
            WHEN v_case IN (1, 3) THEN 'NaN'::numeric
            ELSE 'Infinity'::numeric
        END;

        BEGIN
            INSERT INTO bursar.catalog_auto_recharge_policies(
                catalog_revision_id,
                eligible_topup_keys,
                default_topup_key,
                quantity_min,
                quantity_max,
                quantity,
                balance_min,
                balance_max,
                balance_below,
                rearm_above,
                max_purchases,
                max_charge_minor,
                cooldown_seconds,
                max_consecutive_failures,
                failure_action,
                period_unit,
                period_count,
                period_anchor,
                period_timezone,
                definition
            )
            VALUES (
                v_policy.catalog_revision_id,
                v_policy.eligible_topup_keys,
                v_policy.default_topup_key,
                v_policy.quantity_min,
                v_policy.quantity_max,
                v_policy.quantity,
                v_policy.balance_min,
                CASE
                    WHEN v_case <= 2 THEN v_nonfinite
                    ELSE v_policy.balance_max
                END,
                v_policy.balance_below,
                CASE
                    WHEN v_case > 2 THEN v_nonfinite
                    ELSE v_policy.rearm_above
                END,
                v_policy.max_purchases,
                v_policy.max_charge_minor,
                v_policy.cooldown_seconds,
                v_policy.max_consecutive_failures,
                v_policy.failure_action,
                v_policy.period_unit,
                v_policy.period_count,
                v_policy.period_anchor,
                v_policy.period_timezone,
                v_policy.definition
            );

            RAISE EXCEPTION
                'auto-recharge policy accepted non-finite numeric case %',
                v_case;
        EXCEPTION
            -- Fixed-scale numeric columns can reject Infinity during the
            -- cast before the table CHECK runs; either SQLSTATE proves the
            -- persistence boundary rejected the non-finite value.
            WHEN check_violation OR numeric_value_out_of_range THEN
                NULL;
        END;
    END LOOP;
END
$$;

-- NULLs must be rejected by the checkout boundary itself rather than falling
-- through three-valued predicates into table NOT NULL failures after subject
-- provisioning has begun.
DO $$
DECLARE
    v_subject uuid := '00000000-0000-0000-0000-000000000143';
    v_case integer;
BEGIN
    FOR v_case IN 1..3 LOOP
        BEGIN
            PERFORM bursar.create_checkout_intent(
                v_subject,
                'test-provider',
                'checkout-required-fields',
                CASE WHEN v_case = 1 THEN NULL ELSE 'credit_topup' END,
                'test-product',
                CASE
                    WHEN v_case = 2 THEN NULL
                    ELSE decode(repeat('00', 32), 'hex')
                END,
                CASE
                    WHEN v_case = 3 THEN NULL
                    ELSE now() + interval '1 hour'
                END
            );
            RAISE EXCEPTION 'checkout accepted NULL required field case %',
                v_case;
        EXCEPTION
            WHEN invalid_parameter_value THEN
                NULL;
        END;
    END LOOP;

    IF EXISTS (
        SELECT 1
        FROM bursar.subjects
        WHERE id = v_subject
    ) THEN
        RAISE EXCEPTION 'invalid checkout provisioned a subject';
    END IF;
END
$$;

-- Required enum, boolean, interval, and batch arguments must not exploit SQL's
-- three-valued logic to reach mutation code as NULL.
DO $$
DECLARE
    v_subject uuid := '00000000-0000-0000-0000-000000000144';
    v_team uuid := '00000000-0000-0000-0000-000000000145';
    v_lease uuid := gen_random_uuid();
    v_existing_subject uuid := gen_random_uuid();
    v_result record;
BEGIN
    BEGIN
        PERFORM bursar.account_for_subject(v_subject, NULL);
        RAISE EXCEPTION 'account_for_subject accepted a NULL creation flag';
    EXCEPTION
        WHEN invalid_parameter_value THEN
            NULL;
    END;

    IF EXISTS (
        SELECT 1 FROM (VALUES
            (NULL, NULL::interval), ('typo', NULL), ('renew', NULL),
            ('renew', interval '0'), ('renew', interval '-1 second'), ('release', interval '1 minute')
        ) AS invalid(action, ttl)
        CROSS JOIN LATERAL bursar.change_lease(v_subject, v_lease, invalid.action, invalid.ttl) AS result
        WHERE result.error_code IS DISTINCT FROM 'invalid_request'
    ) THEN
        RAISE EXCEPTION 'change_lease accepted an invalid action or TTL';
    END IF;

    IF (SELECT error_code FROM bursar.change_lease(v_subject, v_lease, 'release')) IS DISTINCT FROM 'missing_lease'
       OR (SELECT error_code FROM bursar.change_lease(v_subject, v_lease, 'renew', interval '1 minute'))
          IS DISTINCT FROM 'missing_lease'
       OR (SELECT error_code FROM bursar.settle_lease(v_subject, v_lease, 0, 'missing'))
          IS DISTINCT FROM 'missing_lease'
    THEN
        RAISE EXCEPTION 'lease mutation did not report a missing lease';
    END IF;
    IF EXISTS (SELECT 1 FROM bursar.subjects WHERE id = v_subject) THEN
        RAISE EXCEPTION 'missing lease provisioned a subject';
    END IF;
    INSERT INTO bursar.subjects(id) VALUES (v_existing_subject);
    PERFORM bursar.change_lease(v_existing_subject, v_lease, 'release');
    IF EXISTS (SELECT 1 FROM bursar.credit_accounts WHERE subject_id = v_existing_subject) THEN
        RAISE EXCEPTION 'missing lease provisioned an account';
    END IF;
    UPDATE bursar.subjects SET pseudonymized_at = now() WHERE id = v_existing_subject;
    BEGIN
        PERFORM bursar.change_lease(v_existing_subject, v_lease, 'release');
        RAISE EXCEPTION 'lease change accepted a pseudonymized subject';
    EXCEPTION
        WHEN object_not_in_prerequisite_state THEN NULL;
    END;

    BEGIN
        PERFORM bursar.targeted_lot_debit(
            '00000000-0000-0000-0000-000000000001',
            NULL,
            1,
            'null-targeted-kind'
        );
        RAISE EXCEPTION 'targeted_lot_debit accepted a NULL kind';
    EXCEPTION
        WHEN invalid_parameter_value THEN
            NULL;
    END;

    BEGIN
        PERFORM bursar.policy_period_window(
            now(),
            NULL,
            1,
            'rolling',
            'UTC'
        );
        RAISE EXCEPTION 'policy_period_window accepted a NULL unit';
    EXCEPTION
        WHEN invalid_parameter_value THEN
            NULL;
    END;

    BEGIN
        PERFORM bursar.policy_period_window(
            now(),
            'day',
            1,
            NULL,
            'UTC'
        );
        RAISE EXCEPTION 'policy_period_window accepted a NULL anchor';
    EXCEPTION
        WHEN invalid_parameter_value THEN
            NULL;
    END;

    IF bursar.change_team_member(v_team, v_subject, 'set', NULL) THEN
        RAISE EXCEPTION 'change_team_member accepted a NULL role';
    END IF;

    BEGIN
        PERFORM bursar.upsert_billing_refund(
            'test-provider', 'test-payment',
            'null-refund-status',
            1,
            NULL,
            NULL,
            now(),
            NULL,
            NULL,
            '{}'::jsonb
        );
        RAISE EXCEPTION 'upsert_billing_refund accepted a NULL status';
    EXCEPTION
        WHEN invalid_parameter_value THEN
            NULL;
    END;

    BEGIN
        PERFORM bursar.upsert_billing_refund(
            'test-provider', 'test-payment',
            'zero-refund-amount',
            0,
            'pending',
            NULL,
            now(),
            NULL,
            NULL,
            '{}'::jsonb
        );
        RAISE EXCEPTION 'upsert_billing_refund accepted a zero amount';
    EXCEPTION
        WHEN invalid_parameter_value THEN
            NULL;
    END;

    BEGIN
        PERFORM bursar.upsert_auto_recharge_profile(
            v_subject,
            NULL,
            'test-provider',
            '00000000-0000-0000-0000-000000000001',
            1,
            1,
            1,
            'day',
            1,
            'rolling',
            'UTC'
        );
        RAISE EXCEPTION 'auto-recharge profile accepted NULL enabled';
    EXCEPTION
        WHEN invalid_parameter_value THEN
            NULL;
    END;

    BEGIN
        PERFORM bursar.upsert_auto_recharge_profile(
            v_subject,
            true,
            'test-provider',
            '00000000-0000-0000-0000-000000000001',
            1,
            1,
            1,
            'day',
            1,
            'rolling',
            'UTC',
            true,
            NULL
        );
        RAISE EXCEPTION 'auto-recharge profile accepted NULL state';
    EXCEPTION
        WHEN invalid_parameter_value THEN
            NULL;
    END;

    IF bursar.advance_auto_recharge_attempt(
        '00000000-0000-0000-0000-000000000001',
        NULL
    ) IS DISTINCT FROM 'rejected' THEN
        RAISE EXCEPTION 'advance_auto_recharge_attempt accepted NULL state';
    END IF;

    SELECT *
    INTO v_result
    FROM bursar.open_subscription_change(
        '00000000-0000-0000-0000-000000000001',
        '00000000-0000-0000-0000-000000000002',
        now(),
        NULL,
        'null-effective-behavior',
        'provider_default',
        NULL,
        NULL
    );
    IF v_result.error_code <> 'invalid_request' THEN
        RAISE EXCEPTION 'open_subscription_change accepted NULL behavior';
    END IF;

    IF bursar.advance_subscription_change(1, NULL) THEN
        RAISE EXCEPTION 'advance_subscription_change accepted NULL state';
    END IF;

    SELECT *
    INTO v_result
    FROM bursar.create_lease_for_operation(
        v_subject,
        'null-ttl',
        1,
        'null-ttl',
        NULL
    );
    IF v_result.error_code <> 'invalid_request' THEN
        RAISE EXCEPTION 'create_lease accepted NULL TTL';
    END IF;

    BEGIN
        PERFORM bursar.claim_outbox_events(
            NULL::integer,
            60,
            NULL::text[]
        );
        RAISE EXCEPTION 'claim_outbox_events accepted NULL limit';
    EXCEPTION
        WHEN invalid_parameter_value THEN
            NULL;
    END;

    BEGIN
        PERFORM bursar.fail_outbox_event(
            1,
            '00000000-0000-0000-0000-000000000001',
            'outbox_delivery_failed:Error',
            NULL,
            10
        );
        RAISE EXCEPTION 'fail_outbox_event accepted NULL retry delay';
    EXCEPTION
        WHEN invalid_parameter_value THEN
            NULL;
    END;

    BEGIN
        PERFORM bursar.run_storage_partition_maintenance(NULL, now());
        RAISE EXCEPTION 'partition maintenance accepted a NULL parent';
    EXCEPTION
        WHEN invalid_parameter_value THEN
            NULL;
    END;

    IF EXISTS (
        SELECT 1
        FROM bursar.subjects
        WHERE id = v_subject
    ) THEN
        RAISE EXCEPTION 'invalid NULL-boundary requests provisioned a subject';
    END IF;
END
$$;

-- Removing a member preserves historical usage provenance without leaving an
-- authorization path open. Re-adding reactivates the same durable identity
-- and deliberately retains lifetime spend-cap consumption.
DO $$
DECLARE
    v_owner uuid := '00000000-0000-0000-0000-000000000148';
    v_member uuid := '00000000-0000-0000-0000-000000000149';
    v_team uuid;
    v_membership_created_at timestamptz;
    v_first record;
    v_replay record;
    v_denied record;
    v_cap_denied record;
    v_after_rejoin record;
    v_balance numeric;
    v_member_count bigint;
    v_total_spent numeric;
BEGIN
    SELECT team_id
    INTO v_team
    FROM bursar.create_team(
        v_owner,
        'Membership history team',
        'team:create:membership-history',
        10
    );

    IF v_team IS NULL
       OR NOT bursar.change_team_member(v_team, v_member, 'set', 'member', 3)
    THEN
        RAISE EXCEPTION 'team membership history fixture failed';
    END IF;

    IF bursar.change_team_member(v_team, v_owner, 'remove')
       OR bursar.change_team_member(v_team, v_owner, 'set', 'admin')
    THEN
        RAISE EXCEPTION 'final owner could be removed or demoted';
    END IF;

    IF bursar.change_team_member(v_team, v_member, NULL)
       OR bursar.change_team_member(v_team, v_member, 'unknown')
       OR bursar.change_team_member(v_team, v_member, 'set', NULL)
       OR bursar.change_team_member(v_team, v_member, 'set', 'remove')
       OR bursar.change_team_member(v_team, v_member, 'set', 'member', -0.0000001)
       OR bursar.change_team_member(v_team, v_member, 'remove', 'owner')
       OR bursar.change_team_member(v_team, v_member, 'remove', NULL, 3)
    THEN
        RAISE EXCEPTION 'invalid membership change accepted';
    END IF;

    SELECT created_at
    INTO v_membership_created_at
    FROM bursar.credit_team_members
    WHERE team_id = v_team
      AND subject_id = v_member;

    SELECT *
    INTO v_first
    FROM bursar.deduct_team(
        v_team,
        v_member,
        2,
        'membership-history-first'
    );

    IF v_first.error_code IS NOT NULL OR v_first.replayed THEN
        RAISE EXCEPTION
            'initial team deduction failed: %',
            row_to_json(v_first);
    END IF;

    IF NOT bursar.change_team_member(v_team, v_member, 'remove') THEN
        RAISE EXCEPTION 'active team member was not removed';
    END IF;

    IF bursar.change_team_member(v_team, v_member, 'remove') THEN
        RAISE EXCEPTION 'inactive team member was removed twice';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM bursar.credit_team_members AS member
        WHERE member.team_id = v_team
          AND member.subject_id = v_member
          AND member.left_at IS NOT NULL
          AND member.created_at = v_membership_created_at
    ) OR NOT EXISTS (
        SELECT 1
        FROM bursar.credit_team_usage_charges AS team_usage
        WHERE team_usage.team_id = v_team
          AND team_usage.subject_id = v_member
          AND team_usage.ledger_entry_id = v_first.entry_id
    )
    THEN
        RAISE EXCEPTION 'removal discarded membership or usage provenance';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM bursar.list_team_members(v_team) AS member
        WHERE member.user_id = v_member
    ) THEN
        RAISE EXCEPTION 'inactive member remained in the active member list';
    END IF;

    SELECT balance, member_count
    INTO v_balance, v_member_count
    FROM bursar.get_team_balance(v_team);

    IF v_balance <> 8 OR v_member_count <> 1 THEN
        RAISE EXCEPTION
            'removal changed balance or active member count: % / %',
            v_balance,
            v_member_count;
    END IF;

    -- An exact retry reports the already-committed result; it does not create
    -- new usage and remains safe after authorization has been revoked.
    SELECT *
    INTO v_replay
    FROM bursar.deduct_team(
        v_team,
        v_member,
        2,
        'membership-history-first'
    );

    SELECT *
    INTO v_denied
    FROM bursar.deduct_team(
        v_team,
        v_member,
        1,
        'membership-history-removed'
    );

    IF v_replay.error_code IS NOT NULL
       OR NOT v_replay.replayed
       OR v_replay.entry_id <> v_first.entry_id
       OR v_denied.error_code <> 'not_team_member'
    THEN
        RAISE EXCEPTION
            'removed-member replay/new-charge semantics failed: % / %',
            row_to_json(v_replay),
            row_to_json(v_denied);
    END IF;

    IF NOT bursar.change_team_member(v_team, v_member, 'set', 'member', 3)
       OR NOT bursar.change_team_member(v_team, v_member, 'set', 'member', 3)
    THEN
        RAISE EXCEPTION 'membership reactivation was not idempotent';
    END IF;

    IF (
        SELECT count(*)
        FROM bursar.credit_team_members AS member
        WHERE member.team_id = v_team
          AND member.subject_id = v_member
          AND member.left_at IS NULL
          AND member.created_at = v_membership_created_at
    ) <> 1
    THEN
        RAISE EXCEPTION 'reactivation created a second membership identity';
    END IF;

    SELECT member.total_spent
    INTO v_total_spent
    FROM bursar.list_team_members(v_team) AS member
    WHERE member.user_id = v_member;

    SELECT *
    INTO v_cap_denied
    FROM bursar.deduct_team(
        v_team,
        v_member,
        2,
        'membership-history-cap-denied'
    );
    SELECT *
    INTO v_after_rejoin
    FROM bursar.deduct_team(
        v_team,
        v_member,
        1,
        'membership-history-after-rejoin'
    );

    IF v_total_spent <> 2
       OR v_cap_denied.error_code <> 'member_spend_cap_exceeded'
       OR v_after_rejoin.error_code IS NOT NULL
       OR v_after_rejoin.replayed
    THEN
        RAISE EXCEPTION
            'reactivation did not retain lifetime spend semantics: % / % / %',
            v_total_spent,
            row_to_json(v_cap_denied),
            row_to_json(v_after_rejoin);
    END IF;
END
$$;

-- A caller key may use the full documented 255-character budget. Internal
-- ledger keys must remain bounded rather than appending a suffix to that key.
DO $$
DECLARE
    v_subject uuid := '00000000-0000-0000-0000-000000000147';
    v_charge record;
BEGIN
    PERFORM bursar.post_credit(
        v_subject,
        'grant',
        5,
        'max-key-seed',
        'max-key-seed'
    );

    SELECT *
    INTO v_charge
    FROM bursar.charge_usage(
        v_subject,
        'max-key-operation',
        1,
        repeat('k', 255)
    );

    IF v_charge.error_code IS NOT NULL
       OR v_charge.charged <> 1
       OR NOT EXISTS (
           SELECT 1
           FROM bursar.credit_ledger_entries AS entry
           WHERE entry.id = v_charge.ledger_entry_id
             AND length(entry.idempotency_key) <= 255
       )
    THEN
        RAISE EXCEPTION
            'max-length usage idempotency key failed: %',
            row_to_json(v_charge);
    END IF;
END
$$;

-- Full-refund remainder is recalculated under the account lock. A distinct
-- key after the full amount was returned must observe no remainder rather than
-- attempting a second refund.
DO $$
DECLARE
    v_subject uuid := '00000000-0000-0000-0000-000000000146';
    v_debit uuid;
    v_first record;
    v_second record;
BEGIN
    PERFORM bursar.post_credit(
        v_subject,
        'grant',
        5,
        'refund-lock-seed',
        'refund-lock-seed'
    );
    SELECT entry_id
    INTO v_debit
    FROM bursar.post_credit(
        v_subject,
        'usage',
        -5,
        'refund-lock-debit',
        'refund-lock-debit'
    );

    SELECT *
    INTO v_first
    FROM bursar.refund_credit_by_entry(
        v_debit,
        NULL,
        'refund-lock-first'
    );
    SELECT *
    INTO v_second
    FROM bursar.refund_credit_by_entry(
        v_debit,
        NULL,
        'refund-lock-second'
    );

    IF v_first.error_code IS NOT NULL
       OR v_first.replayed
       OR v_second.error_code <> 'nothing_to_refund'
    THEN
        RAISE EXCEPTION
            'full refund remainder was not serialized: % / %',
            row_to_json(v_first),
            row_to_json(v_second);
    END IF;
END
$$;

-- Event-scoped grants bind every semantic input to the event key. Exact
-- retries normalize region case, while divergent referrer, region, or metadata
-- cannot silently replay an earlier financial award.
DO $$
DECLARE
    v_revision uuid;
    v_subject uuid := '00000000-0000-0000-0000-000000000150';
    v_referrer uuid := '00000000-0000-0000-0000-000000000151';
    v_other_referrer uuid := '00000000-0000-0000-0000-000000000152';
    v_first record;
    v_exact record;
    v_conflict record;
    v_bucket_result record;
    v_large_metadata jsonb := jsonb_build_object(
        'padding',
        repeat('x', 16365)
    );
BEGIN
    SELECT revision_id
    INTO v_revision
    FROM bursar.publish_and_activate_catalog(
        1,
        $json$
        {
          "version": 1,
          "credits": {
            "buckets": {
              "default": {
                "priority": 10,
                "expiry": {"type": "never"}
              }
            },
            "default_bucket": "default",
            "grant_programs": {
              "event-grant": {
                "trigger": "manual",
                "awards": [
                  {
                    "recipient": "subject",
                    "amount": "1",
                    "bucket": "default"
                  }
                ],
                "availability": {"regions": ["US", "CA"]},
                "max_awards_per_subject": 10,
                "idempotency_scope": "event"
              }
            }
          }
        }
        $json$::jsonb,
        'grant-event-idempotency'
    );

    SELECT *
    INTO v_first
    FROM bursar.execute_grant_program(
        'manual',
        'event-grant',
        v_subject,
        'event-1',
        v_referrer,
        'us',
        '{"source":"campaign-a"}'::jsonb
    );
    SELECT *
    INTO v_exact
    FROM bursar.execute_grant_program(
        'manual',
        'event-grant',
        v_subject,
        'event-1',
        v_referrer,
        ' us ',
        '{"source":"campaign-a"}'::jsonb
    );

    IF v_first.error_code IS NOT NULL
       OR v_first.replayed
       OR v_exact.error_code IS NOT NULL
       OR NOT v_exact.replayed
       OR v_exact.ledger_entry_id <> v_first.ledger_entry_id
    THEN
        RAISE EXCEPTION
            'exact grant-program retry did not replay: % / %',
            row_to_json(v_first),
            row_to_json(v_exact);
    END IF;

    IF NOT bursar.is_bounded_json_object(v_large_metadata, 16384) THEN
        RAISE EXCEPTION 'grant metadata boundary fixture is not valid';
    END IF;

    SELECT *
    INTO v_conflict
    FROM bursar.execute_grant_program(
        'manual',
        'event-grant',
        v_subject,
        'event-invalid-blank-region',
        v_referrer,
        '   ',
        '{}'::jsonb
    );
    IF v_conflict.error_code <> 'invalid_request' THEN
        RAISE EXCEPTION 'blank grant region was accepted';
    END IF;

    SELECT *
    INTO v_conflict
    FROM bursar.execute_grant_program(
        'manual',
        'event-grant',
        v_subject,
        'event-invalid-large-region',
        v_referrer,
        repeat('U', 256),
        '{}'::jsonb
    );
    IF v_conflict.error_code <> 'invalid_request' THEN
        RAISE EXCEPTION 'oversized grant region was accepted';
    END IF;

    SELECT *
    INTO v_conflict
    FROM bursar.execute_grant_program(
        'manual',
        'event-grant',
        v_subject,
        'event-invalid-malformed-region',
        v_referrer,
        'US1',
        '{}'::jsonb
    );
    IF v_conflict.error_code <> 'invalid_request' THEN
        RAISE EXCEPTION 'malformed grant region was accepted';
    END IF;

    SELECT *
    INTO v_conflict
    FROM bursar.execute_grant_program(
        'manual',
        'event-grant',
        v_subject,
        'event-enriched-metadata-too-large',
        v_referrer,
        'US',
        v_large_metadata
    );
    IF v_conflict.error_code <> 'invalid_request' THEN
        RAISE EXCEPTION 'enriched grant event metadata exceeded its budget';
    END IF;

    SELECT *
    INTO v_conflict
    FROM bursar.execute_grant_program(
        'manual',
        'event-grant',
        v_subject,
        'event-1',
        v_other_referrer,
        'US',
        '{"source":"campaign-a"}'::jsonb
    );
    IF v_conflict.error_code <> 'idempotency_conflict'
       OR EXISTS (
           SELECT 1
           FROM bursar.subjects
           WHERE id = v_other_referrer
       )
    THEN
        RAISE EXCEPTION
            'grant referrer conflict was replayed or provisioned state: %',
            row_to_json(v_conflict);
    END IF;

    SELECT *
    INTO v_conflict
    FROM bursar.execute_grant_program(
        'manual',
        'event-grant',
        v_subject,
        'event-1',
        v_referrer,
        'CA',
        '{"source":"campaign-a"}'::jsonb
    );
    IF v_conflict.error_code <> 'idempotency_conflict' THEN
        RAISE EXCEPTION 'grant region conflict was silently replayed';
    END IF;

    SELECT *
    INTO v_conflict
    FROM bursar.execute_grant_program(
        'manual',
        'event-grant',
        v_subject,
        'event-1',
        v_referrer,
        'US',
        '{"source":"campaign-b"}'::jsonb
    );
    IF v_conflict.error_code <> 'idempotency_conflict' THEN
        RAISE EXCEPTION 'grant metadata conflict was silently replayed';
    END IF;

    SELECT *
    INTO v_bucket_result
    FROM bursar.post_credit(
        v_subject,
        'grant',
        1,
        'bucket-validation',
        'bucket-null',
        '{}'::jsonb,
        NULL,
        v_revision
    );
    IF v_bucket_result.error_code IS NOT NULL THEN
        RAISE EXCEPTION 'NULL bucket no longer resolves the catalog default';
    END IF;

    SELECT *
    INTO v_bucket_result
    FROM bursar.post_credit(
        v_subject,
        'grant',
        1,
        'bucket-validation',
        'bucket-too-long',
        '{}'::jsonb,
        repeat('b', 256),
        v_revision
    );
    IF v_bucket_result.error_code <> 'invalid_request' THEN
        RAISE EXCEPTION 'oversized bucket key reached catalog resolution';
    END IF;

    SELECT *
    INTO v_bucket_result
    FROM bursar.post_credit(
        v_subject,
        'grant',
        1,
        'bucket-validation',
        'bucket-not-canonical',
        '{}'::jsonb,
        ' default ',
        v_revision
    );
    IF v_bucket_result.error_code <> 'invalid_request' THEN
        RAISE EXCEPTION 'non-canonical bucket key was accepted';
    END IF;
END
$$;

-- Failure transitions are fenced by a live lease just like completion.
-- Expired workers cannot reschedule/dead-letter work before or after a new
-- claimant rotates the token.
DO $$
DECLARE
    v_billing_first record;
    v_billing_second record;
    v_outbox_id bigint;
    v_outbox_first record;
    v_outbox_second record;
    v_stale_failed boolean;
    v_current_failed boolean;
BEGIN
    SELECT *
    INTO v_billing_first
    FROM bursar.claim_billing_event(
        'stripe',
        'evt-stale-failure-fence',
        'test.event',
        '{}'::jsonb,
        60,
        3
    );

    UPDATE bursar.billing_events
    -- Expiry inside this same transaction must release the worker lease.
    SET claim_expires_at = clock_timestamp()
    WHERE id = v_billing_first.event_id;

    v_stale_failed := bursar.finish_billing_event(
        'stripe',
        'evt-stale-failure-fence',
        v_billing_first.claim_token,
        'failed',
        'stale worker'
    );
    IF v_stale_failed THEN
        RAISE EXCEPTION 'expired billing worker retained failure authority';
    END IF;

    SELECT *
    INTO v_billing_second
    FROM bursar.claim_billing_event(
        'stripe',
        'evt-stale-failure-fence',
        'test.event',
        '{}'::jsonb,
        60,
        3
    );

    IF bursar.finish_billing_event(
        'stripe', 'evt-stale-failure-fence', v_billing_second.claim_token, 'ignored'
    ) OR bursar.finish_billing_event(
        'stripe', 'evt-stale-failure-fence', v_billing_second.claim_token, 'completed', 'invalid'
    ) OR bursar.finish_billing_event(
        'stripe', 'evt-stale-failure-fence', v_billing_second.claim_token, 'failed', repeat('x', 8193)
    ) THEN
        RAISE EXCEPTION 'invalid billing outcome consumed the current claim';
    END IF;

    v_stale_failed := bursar.finish_billing_event(
        'stripe',
        'evt-stale-failure-fence',
        v_billing_first.claim_token,
        'failed',
        'superseded worker'
    );
    v_current_failed := bursar.finish_billing_event(
        'stripe',
        'evt-stale-failure-fence',
        v_billing_second.claim_token,
        'failed',
        'current worker'
    );
    IF v_billing_second.result <> 'claimed'
       OR v_billing_second.claim_token = v_billing_first.claim_token
       OR v_stale_failed
       OR NOT v_current_failed
    THEN
        RAISE EXCEPTION 'billing failure fencing did not rotate authority';
    END IF;

    INSERT INTO bursar.event_outbox(
        topic,
        aggregate_type,
        aggregate_id,
        idempotency_key,
        payload
    )
    VALUES (
        'test.stale-failure-fence',
        'test',
        '00000000-0000-0000-0000-000000000153',
        'test-stale-failure-fence',
        '{}'::jsonb
    )
    RETURNING id INTO v_outbox_id;

    SELECT *
    INTO v_outbox_first
    FROM bursar.claim_outbox_events(
        1,
        60,
        ARRAY['test.stale-failure-fence']::text[]
    );

    UPDATE bursar.event_outbox
    SET available_at = now() - interval '1 second'
    WHERE id = v_outbox_id;

    v_stale_failed := bursar.fail_outbox_event(
        v_outbox_id,
        v_outbox_first.claim_token,
        'outbox_delivery_failed:Expired',
        0,
        10
    );
    IF v_stale_failed THEN
        RAISE EXCEPTION 'expired outbox worker retained failure authority';
    END IF;

    SELECT *
    INTO v_outbox_second
    FROM bursar.claim_outbox_events(
        1,
        60,
        ARRAY['test.stale-failure-fence']::text[]
    );

    v_stale_failed := bursar.fail_outbox_event(
        v_outbox_id,
        v_outbox_first.claim_token,
        'outbox_delivery_failed:Superseded',
        0,
        10
    );
    v_current_failed := bursar.fail_outbox_event(
        v_outbox_id,
        v_outbox_second.claim_token,
        'outbox_delivery_failed:Retry',
        0,
        10
    );
    IF v_outbox_second.event_id <> v_outbox_id
       OR v_outbox_second.claim_token = v_outbox_first.claim_token
       OR v_stale_failed
       OR NOT v_current_failed
    THEN
        RAISE EXCEPTION 'outbox failure fencing did not rotate authority';
    END IF;
END
$$;

ROLLBACK;

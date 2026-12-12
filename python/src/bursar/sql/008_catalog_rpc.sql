-- Migration: 008_catalog_rpc.sql
-- Purpose: Publish immutable catalog revisions and resolve active policy state.
-- Depends on: 001_schema_and_types.sql through 007_indexes.sql.
-- Security: SECURITY DEFINER entry points use an empty search path and the
--   transaction-local tenant context; catalog activation is serialized per tenant.

-- Validate overrides once, at activation or on a publish-only request.
CREATE FUNCTION bursar.valid_plan_rollout(p_rollout jsonb)
RETURNS boolean
LANGUAGE sql IMMUTABLE SET search_path TO '' AS $$
    SELECT CASE WHEN p_rollout IN ('{}'::jsonb, '{"plans": {}}'::jsonb) THEN true
        ELSE extensions.jsonb_matches_schema($schema$
    {
      "type": "object",
      "additionalProperties": false,
      "properties": {
        "plans": {
          "type": "object",
          "additionalProperties": {
            "type": "object",
            "additionalProperties": false,
            "properties": {
              "effective": {
                "enum": [
                  "immediate",
                  "next_renewal",
                  "new_assignments_only"
                ]
              },
              "include_pinned": {"type": "boolean"}
            },
            "required": ["effective"]
          }
        }
      }
    }
    $schema$::json, p_rollout) IS TRUE
    END
$$;

-- Validate and hash the complete catalog document, then project one immutable
-- tenant revision under the catalog activation advisory lock. Identical source
-- digests replay the existing revision; activation and rollout remain one
-- transaction, and policy numerics are stored without crossing the ledger boundary.

CREATE FUNCTION bursar.publish_and_activate_catalog(
    p_yaml_schema_version integer,
    p_source_document jsonb,
    p_label text DEFAULT NULL,
    p_activate boolean DEFAULT TRUE,
    p_rollout jsonb DEFAULT '{"plans": {}}'::jsonb
)
RETURNS TABLE (
    revision_id uuid,
    revision_no bigint,
    status bursar.catalog_revision_status
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_revision uuid;
    v_no bigint;
    v_digest bytea;
    v_default_bucket text;
    v_operations jsonb := COALESCE(p_source_document #> '{pricing,operations}', '{}'::jsonb);
    v_cards jsonb := COALESCE(p_source_document #> '{pricing,rate_cards}', '{}'::jsonb);
    v_provider_environment text := bursar.current_provider_environment();
    v_status bursar.catalog_revision_status;
    v_binding record;
    v_provider_field text;
    v_reference jsonb;
    v_recharge jsonb := NULLIF(p_source_document #> '{commerce,auto_recharge}', 'null'::jsonb);
    v_eligible_topups text[];
BEGIN
    IF p_activate IS NULL
       OR p_yaml_schema_version IS NULL
       OR p_yaml_schema_version <> 1
       OR p_source_document IS NULL
       OR (NOT p_activate AND NOT bursar.valid_plan_rollout(p_rollout))
       OR (
           p_label IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_label, 255)
       )
    THEN
        RAISE EXCEPTION 'invalid_catalog' USING ERRCODE = '22023';
    END IF;

    PERFORM bursar.require_catalog_document_shape(p_source_document);

    -- The schema fixes each provider's ID field and discriminator. Check that
    -- the reference belongs to the declared provider and bind bare IDs to
    -- the current environment before hashing. Rewrite each reference at most once.
    FOR v_binding IN
        SELECT offer.key AS offer_key, provider.key AS provider_key,
               provider.value AS reference,
               p_source_document #>> ARRAY['commerce','providers',provider.key,'type'] AS provider_type
        FROM jsonb_each(p_source_document #> '{commerce,offers}') AS offer
        CROSS JOIN LATERAL jsonb_each(offer.value->'providers') AS provider
    LOOP
        v_provider_field := CASE v_binding.provider_type
            WHEN 'stripe' THEN 'price_id'
            WHEN 'dodo' THEN 'product_id'
            WHEN 'custom' THEN 'external_id'
        END;
        IF v_provider_field IS NULL OR NOT v_binding.reference ? v_provider_field THEN
            RAISE EXCEPTION 'unknown or incompatible catalog provider reference' USING ERRCODE = '22023';
        END IF;

        v_reference := v_binding.reference;
        IF NOT v_reference ? 'type' THEN
            v_reference := v_reference || jsonb_build_object(
                'type', CASE v_binding.provider_type WHEN 'stripe' THEN 'stripe_price' ELSE 'dodo_product' END
            );
        END IF;
        IF jsonb_typeof(v_reference->v_provider_field) = 'string' THEN
            v_reference := jsonb_set(
                v_reference, ARRAY[v_provider_field],
                jsonb_build_object(v_provider_environment, v_reference->v_provider_field)
            );
        END IF;
        IF v_reference <> v_binding.reference THEN
            p_source_document := jsonb_set(p_source_document,
                ARRAY['commerce','offers',v_binding.offer_key,'providers',v_binding.provider_key], v_reference);
        END IF;
    END LOOP;

    -- Publication stores a fully expanded catalog. Shorthand is resolved by
    -- SDKs before this boundary so no accepted authoring field is ignored.
    IF COALESCE(p_source_document->'credits', '{}'::jsonb) ? 'on_signup'
       OR EXISTS (
           SELECT 1 FROM jsonb_each(v_operations) op
           WHERE op.value ? 'charge'
       )
    THEN
        RAISE EXCEPTION 'catalog shorthand must be expanded before publication' USING ERRCODE = '22023';
    END IF;

    v_default_bucket := p_source_document #>> '{credits,default_bucket}';

    IF v_default_bucket IS NOT NULL AND NOT COALESCE(
        p_source_document #> '{credits,buckets}', '{}'::jsonb
    ) ? v_default_bucket THEN
        RAISE EXCEPTION 'credits.default_bucket must select configured bucket' USING ERRCODE = '22023';
    END IF;

    IF EXISTS (
        SELECT 1 FROM jsonb_each(p_source_document #> '{credits,buckets}')
        GROUP BY (value->>'priority')::integer HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION 'credit bucket priorities must be unique' USING ERRCODE = '22023';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM jsonb_each(p_source_document->'plans') AS plan
        JOIN jsonb_each(p_source_document #> '{credits,buckets}') AS bucket
          ON (bucket.value->>'priority')::integer =
             (plan.value #>> '{credit_allowance,priority}')::integer
    ) THEN
        RAISE EXCEPTION 'credit allowance priority must not conflict with a bucket priority'
            USING ERRCODE = '22023';
    END IF;

    IF v_default_bucket IS NULL AND EXISTS (
        SELECT 1 FROM jsonb_each(p_source_document->'plans') WHERE value #> '{credit_allowance,window}' IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'credit allowance requires credits.default_bucket' USING ERRCODE = '22023';
    END IF;

    -- An omitted rollout already defaults to immediate without an offer.
    IF EXISTS (
        SELECT 1 FROM jsonb_each(p_source_document->'plans') AS plan
        WHERE plan.value #>> '{evolution,default_rollout}' = 'next_renewal'
          AND NOT EXISTS (
              SELECT 1 FROM jsonb_each(p_source_document #> '{commerce,offers}') AS offer
              WHERE offer.value->>'type' = 'subscription' AND offer.value->>'plan' = plan.key
          )
    ) THEN
        RAISE EXCEPTION 'next_renewal default rollout requires a subscription offer' USING ERRCODE = '22023';
    END IF;

    PERFORM pg_advisory_xact_lock(
        hashtextextended(
            'bursar.tenant:'
            || bursar.require_tenant_id()::text
            || ':catalog.active',
            0
        )
    );

    v_digest := pg_catalog.sha256(convert_to(p_source_document::text, 'UTF8'));

    SELECT
        id,
        catalog_revisions.revision_no,
        catalog_revisions.status
    INTO v_revision, v_no, v_status
    FROM bursar.catalog_revisions
    WHERE yaml_schema_version = p_yaml_schema_version
      AND digest = v_digest
    FOR UPDATE;

    IF FOUND THEN
        IF p_activate THEN
            SELECT activated.status INTO v_status
            FROM bursar.activate_catalog_revision(v_no, p_rollout) AS activated;
        END IF;
        RETURN QUERY SELECT v_revision, v_no, v_status;
        RETURN;
    END IF;

    INSERT INTO bursar.catalog_revisions(
        yaml_schema_version,
        source_document,
        digest,
        status,
        label,
        published_at
    )
    VALUES (
        p_yaml_schema_version,
        p_source_document,
        v_digest,
        'published',
        p_label,
        clock_timestamp()
    )
    RETURNING id, catalog_revisions.revision_no, catalog_revisions.status
    INTO v_revision, v_no, v_status;

    INSERT INTO bursar.catalog_buckets(
        catalog_revision_id, bucket_key, priority, expiry_policy, is_default
    )
    SELECT
        v_revision,
        bucket_entry.key,
        (bucket_entry.value->>'priority')::integer,
        COALESCE(bucket_entry.value->'expiry', '{"type":"never"}'::jsonb),
        bucket_entry.key IS NOT DISTINCT FROM v_default_bucket
    FROM jsonb_each(p_source_document #> '{credits,buckets}') AS bucket_entry;

    -- The source schema checks the pricing shapes. Enforce key and size
    -- limits, then resolve every reference inside this revision only.
    IF EXISTS (
        SELECT 1 FROM jsonb_each(v_operations) AS op
        WHERE NOT bursar.is_nonempty_bounded_text(op.key, 255)
           OR NOT bursar.is_bounded_json_object(op.value, 262144)
           OR octet_length((op.value->'measures')::text) > 65536
           OR octet_length((op.value->'dimensions')::text) > 65536
    ) THEN
        RAISE EXCEPTION 'invalid_catalog: invalid operation key or size' USING ERRCODE = '22023';
    END IF;

    IF EXISTS (
        SELECT 1 FROM jsonb_each(v_cards) AS card
        WHERE NOT bursar.is_nonempty_bounded_text(card.key, 255)
           OR NOT bursar.is_bounded_json_object(card.value, 262144)
    ) THEN
        RAISE EXCEPTION 'invalid_catalog: invalid rate card key or size' USING ERRCODE = '22023';
    END IF;

    IF EXISTS (
        SELECT 1 FROM jsonb_each(v_cards) AS card
        WHERE card.value->>'extends' IS NOT NULL AND NOT v_cards ? (card.value->>'extends')
    ) THEN
        RAISE EXCEPTION 'invalid_catalog: unknown parent rate card' USING ERRCODE = '22023';
    END IF;

    -- Each card has one parent at most. Once parents are known, only a
    -- cycle can leave a card unreachable from every root.
    IF EXISTS (
        WITH RECURSIVE cards AS (
            SELECT key, value->>'extends' AS parent FROM jsonb_each(v_cards)
        ), rooted AS (
            SELECT key FROM cards WHERE parent IS NULL
            UNION ALL
            SELECT child.key FROM cards AS child JOIN rooted ON rooted.key = child.parent
        )
        SELECT key FROM cards EXCEPT SELECT key FROM rooted
    ) THEN
        RAISE EXCEPTION 'invalid_catalog: rate-card inheritance cycle' USING ERRCODE = '22023';
    END IF;

    IF EXISTS (
        SELECT 1 FROM jsonb_each(v_cards) AS card
        CROSS JOIN LATERAL jsonb_object_keys(card.value->'operations') AS priced(operation_key)
        WHERE NOT v_operations ? priced.operation_key
    ) THEN
        RAISE EXCEPTION 'invalid_catalog: rate card prices an unknown operation' USING ERRCODE = '22023';
    END IF;

    -- The revision already stores the full validated definitions. Limit
    -- each policy and program (including all its awards) before projection.
    IF EXISTS (
        SELECT 1 FROM jsonb_each(p_source_document #> '{credits,policies}')
        WHERE octet_length(value::text) > 262144
    ) OR EXISTS (
        SELECT 1 FROM jsonb_each(p_source_document #> '{credits,grant_programs}')
        WHERE octet_length(value::text) > 262144
    ) THEN
        RAISE EXCEPTION 'invalid_catalog: oversized credit policy or grant program' USING ERRCODE = '22023';
    END IF;

    INSERT INTO bursar.catalog_credit_policies(
        catalog_revision_id,
        policy_key,
        policy_type,
        credit_limit
    )
    SELECT
        v_revision,
        policy_entry.key,
        policy_entry.value->>'type',
        CASE policy_entry.value->>'type'
            WHEN 'credit_line'
                THEN (policy_entry.value->>'limit')::numeric
        END
    FROM jsonb_each(
        COALESCE(
            p_source_document #> '{credits,policies}',
            '{}'::jsonb
        )
    ) AS policy_entry(key, value);

    INSERT INTO bursar.catalog_admission_policies(
        catalog_revision_id,
        policy_key,
        max_in_flight,
        definition
    )
    SELECT
        v_revision,
        policy_entry.key,
        (policy_entry.value->>'max_in_flight')::integer,
        policy_entry.value
    FROM jsonb_each(
        COALESCE(
            p_source_document #> '{admission,policies}',
            '{}'::jsonb
        )
    ) AS policy_entry(key, value);

    INSERT INTO bursar.catalog_entitlement_features(catalog_revision_id, feature_key, definition)
    SELECT v_revision, feature.key, feature.value
    FROM jsonb_each(p_source_document #> '{entitlements,features}') AS feature;

    INSERT INTO bursar.catalog_plans(
        catalog_revision_id,
        plan_key,
        display_name,
        description,
        rate_card,
        allowed_operations,
        credit_policy_key,
        admission_policy_key,
        default_rollout,
        credit_allowance_amount,
        credit_allowance_priority,
        credit_allowance_bucket,
        credit_allowance_reset_unit,
        credit_allowance_reset_count,
        credit_allowance_reset_anchor,
        credit_allowance_reset_timezone,
        definition
    )
    SELECT
        v_revision,
        plan_entry.key,
        plan_entry.value->>'display_name',
        plan_entry.value->>'description',
        plan_entry.value->>'rate_card',
        ARRAY(
            SELECT jsonb_array_elements_text(
                CASE WHEN jsonb_typeof(plan_entry.value->'allowed_operations') = 'array'
                    THEN plan_entry.value->'allowed_operations' ELSE '[]'::jsonb END
            )
        ),
        plan_entry.value->>'credit_policy',
        plan_entry.value->>'admission_policy',
        COALESCE(
            plan_entry.value #>> '{evolution,default_rollout}',
            CASE WHEN EXISTS (
                SELECT 1
                FROM jsonb_each(
                    COALESCE(
                        p_source_document #> '{commerce,offers}',
                        '{}'::jsonb
                    )
                ) AS subscription_offer(key, value)
                WHERE subscription_offer.value->>'type' = 'subscription'
                  AND subscription_offer.value->>'plan' = plan_entry.key
            )
            THEN 'next_renewal'
            ELSE 'immediate'
            END
        ),
        (plan_entry.value #>> '{credit_allowance,amount}')::numeric,
        (plan_entry.value #>> '{credit_allowance,priority}')::integer,
        CASE WHEN allowance.period IS NOT NULL THEN v_default_bucket END,
        COALESCE(
            allowance.period->>'unit',
            allowance.period #>> '{interval,unit}',
            allowance.period #>> '{duration,unit}'
        ),
        CASE WHEN allowance.period IS NOT NULL THEN COALESCE(
            (allowance.period->>'count')::integer,
            (allowance.period #>> '{interval,count}')::integer,
            (allowance.period #>> '{duration,count}')::integer,
            1
        ) END,
        allowance.period->>'type',
        CASE WHEN allowance.period IS NOT NULL THEN COALESCE(allowance.period->>'timezone', 'UTC') END,
        plan_entry.value
    FROM jsonb_each(p_source_document->'plans') AS plan_entry
    CROSS JOIN LATERAL (SELECT plan_entry.value #> '{credit_allowance,window}' AS period) AS allowance;

    INSERT INTO bursar.catalog_plan_features(
        catalog_revision_id,
        plan_key,
        feature_key,
        feature_value
    )
    SELECT
        v_revision,
        plan_entry.key,
        feature_entry.key,
        feature_entry.value
    FROM jsonb_each(
        COALESCE(p_source_document->'plans', '{}'::jsonb)
    ) AS plan_entry(key, value)
    CROSS JOIN LATERAL jsonb_each(
        COALESCE(plan_entry.value->'features', '{}'::jsonb)
    ) AS feature_entry(key, value);

    INSERT INTO bursar.catalog_plan_quotas(
        catalog_revision_id,
        plan_key,
        quota_key,
        operation_key,
        measure_key,
        quota_limit,
        window_policy,
        enforcement,
        emit_at_percent,
        definition
    )
    SELECT
        v_revision,
        plan_entry.key,
        quota_entry.key,
        quota_entry.value->>'operation',
        quota_entry.value->>'measure',
        (quota_entry.value->>'limit')::numeric,
        quota_entry.value->'window',
        quota_entry.value->>'enforcement',
        ARRAY(
            SELECT value::integer
            FROM jsonb_array_elements_text(
                COALESCE(
                    quota_entry.value->'emit_at_percent',
                    '[]'::jsonb
                )
            )
        ),
        quota_entry.value
    FROM jsonb_each(
        COALESCE(p_source_document->'plans', '{}'::jsonb)
    ) AS plan_entry(key, value)
    CROSS JOIN LATERAL jsonb_each(
        COALESCE(plan_entry.value->'quotas', '{}'::jsonb)
    ) AS quota_entry(key, value);

    INSERT INTO bursar.catalog_grant_programs(
        catalog_revision_id,
        program_key,
        trigger_type,
        availability,
        eligibility,
        max_awards_per_subject,
        idempotency_scope
    )
    SELECT
        v_revision,
        program_entry.key,
        program_entry.value->>'trigger',
        program_entry.value->'availability',
        COALESCE(program_entry.value->'eligibility', '{}'::jsonb),
        COALESCE(
            (program_entry.value->>'max_awards_per_subject')::integer,
            1
        ),
        COALESCE(
            program_entry.value->>'idempotency_scope',
            'subject'
        )
    FROM jsonb_each(
        COALESCE(
            p_source_document #> '{credits,grant_programs}',
            '{}'::jsonb
        )
    ) AS program_entry(key, value);

    INSERT INTO bursar.catalog_grant_awards(
        catalog_revision_id,
        grant_program_id,
        award_index,
        recipient,
        amount,
        bucket_key,
        expiry_policy
    )
    SELECT
        v_revision,
        program.id,
        award.ordinality::integer - 1,
        COALESCE(award.value->>'recipient', 'subject'),
        (award.value->>'amount')::numeric,
        award.value->>'bucket',
        NULLIF(award.value->'expiry', 'null'::jsonb)
    FROM jsonb_each(
        COALESCE(
            p_source_document #> '{credits,grant_programs}',
            '{}'::jsonb
        )
    ) AS program_entry(key, value)
    JOIN bursar.catalog_grant_programs AS program
      ON program.catalog_revision_id = v_revision
     AND program.program_key = program_entry.key
    CROSS JOIN LATERAL jsonb_array_elements(
        program_entry.value->'awards'
    ) WITH ORDINALITY AS award(value, ordinality);

    INSERT INTO bursar.catalog_offers(
        catalog_revision_id,
        offer_key,
        display_name,
        description,
        sort_order,
        availability,
        amount_minor,
        currency,
        tax_behavior,
        plan_key,
        billing_unit,
        billing_count,
        trial_policy,
        cycle_grant_amount,
        cycle_grant_bucket_key,
        cycle_grant_renewal,
        cycle_grant_expiry_policy,
        definition
    )
    SELECT
        v_revision,
        offer_entry.key,
        offer_entry.value->>'display_name',
        offer_entry.value->>'description',
        COALESCE((offer_entry.value->>'sort_order')::integer, 0),
        offer_entry.value->'availability',
        (offer_entry.value #>> '{price,amount_minor}')::bigint,
        upper(offer_entry.value #>> '{price,currency}'),
        COALESCE(
            offer_entry.value #>> '{price,tax_behavior}',
            'unspecified'
        ),
        offer_entry.value->>'plan',
        offer_entry.value #>> '{billing_interval,unit}',
        COALESCE(
            (
                offer_entry.value
                    #>> '{billing_interval,count}'
            )::integer,
            1
        ),
        offer_entry.value->'trial',
        (
            offer_entry.value #>> '{cycle_grant,amount}'
        )::numeric,
        offer_entry.value #>> '{cycle_grant,bucket}',
        offer_entry.value #>> '{cycle_grant,renewal}',
        offer_entry.value #> '{cycle_grant,expiry}',
        offer_entry.value
    FROM jsonb_each(
        COALESCE(
            p_source_document #> '{commerce,offers}',
            '{}'::jsonb
        )
    ) AS offer_entry(key, value)
    WHERE offer_entry.value->>'type' = 'subscription';

    INSERT INTO bursar.catalog_topups(
        catalog_revision_id,
        topup_key,
        display_name,
        description,
        sort_order,
        availability,
        amount_minor,
        currency,
        tax_behavior,
        credits_per_unit,
        bucket_key,
        min_quantity,
        max_quantity,
        default_quantity,
        expiry_policy,
        lot_behavior,
        definition
    )
    SELECT
        v_revision,
        offer_entry.key,
        offer_entry.value->>'display_name',
        offer_entry.value->>'description',
        COALESCE((offer_entry.value->>'sort_order')::integer, 0),
        offer_entry.value->'availability',
        (offer_entry.value #>> '{price,amount_minor}')::bigint,
        upper(offer_entry.value #>> '{price,currency}'),
        COALESCE(
            offer_entry.value #>> '{price,tax_behavior}',
            'unspecified'
        ),
        (offer_entry.value->>'credits_per_unit')::numeric,
        offer_entry.value->>'bucket',
        COALESCE(
            (offer_entry.value #>> '{quantity,minimum}')::integer,
            1
        ),
        COALESCE(
            (offer_entry.value #>> '{quantity,maximum}')::integer,
            1
        ),
        COALESCE(
            (offer_entry.value #>> '{quantity,default}')::integer,
            1
        ),
        NULLIF(offer_entry.value->'expiry', 'null'::jsonb),
        COALESCE(
            offer_entry.value->>'lot_behavior',
            'separate_lots'
        ),
        offer_entry.value
    FROM jsonb_each(
        COALESCE(
            p_source_document #> '{commerce,offers}',
            '{}'::jsonb
        )
    ) AS offer_entry(key, value)
    WHERE offer_entry.value->>'type' = 'topup';

    INSERT INTO bursar.catalog_provider_refs(
        catalog_revision_id,
        provider,
        provider_environment,
        lookup_type,
        lookup_value,
        object_type,
        object_key
    )
    SELECT
        v_revision,
        provider_entry.key,
        binding.key,
        CASE provider_entry.value->>'type'
            WHEN 'stripe_price' THEN 'price_id'
            WHEN 'dodo_product' THEN 'product_id'
            WHEN 'custom_object'
                THEN provider_entry.value->>'object_kind'
        END,
        binding.value,
        CASE offer_entry.value->>'type'
            WHEN 'subscription' THEN 'offer'
            ELSE 'topup'
        END,
        offer_entry.key
    FROM jsonb_each(
        COALESCE(
            p_source_document #> '{commerce,offers}',
            '{}'::jsonb
        )
    ) AS offer_entry(key, value)
    CROSS JOIN LATERAL jsonb_each(
        COALESCE(offer_entry.value->'providers', '{}'::jsonb)
    ) AS provider_entry(key, value)
    CROSS JOIN LATERAL jsonb_each_text(CASE provider_entry.value->>'type'
        WHEN 'stripe_price' THEN provider_entry.value->'price_id'
        WHEN 'dodo_product' THEN provider_entry.value->'product_id'
        WHEN 'custom_object' THEN provider_entry.value->'external_id'
    END) AS binding(key, value);

    IF v_recharge IS NOT NULL THEN
        v_eligible_topups := ARRAY(SELECT jsonb_array_elements_text(v_recharge->'eligible_topups'));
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
            v_revision,
            v_eligible_topups,
            v_eligible_topups[1],
            (v_recharge #>> '{quantity,minimum}')::integer,
            (v_recharge #>> '{quantity,maximum}')::integer,
            (v_recharge #>> '{quantity,default}')::integer,
            (v_recharge #>> '{balance_below,minimum}')::numeric,
            (v_recharge #>> '{balance_below,maximum}')::numeric,
            (v_recharge #>> '{balance_below,default}')::numeric,
            (v_recharge->>'rearm_above')::numeric,
            (v_recharge #>> '{limits,max_purchases}')::integer,
            COALESCE(
                (v_recharge #>> '{limits,max_charge_minor}')::bigint,
                (SELECT max(amount_minor * max_quantity)
                 FROM bursar.catalog_topups
                 WHERE catalog_revision_id = v_revision
                   AND topup_key = ANY(v_eligible_topups))
            ),
            COALESCE(
                (v_recharge #>> '{limits,cooldown,count}')::integer *
                CASE v_recharge #>> '{limits,cooldown,unit}'
                    WHEN 'second' THEN 1
                    WHEN 'minute' THEN 60
                    WHEN 'hour' THEN 3600
                    WHEN 'day' THEN 86400
                    WHEN 'week' THEN 604800
                END,
                1
            ),
            COALESCE((v_recharge #>> '{limits,max_consecutive_failures}')::integer, 3),
            COALESCE(v_recharge #>> '{limits,failure_action}', 'pause'),
            COALESCE(v_recharge #>> '{limits,window,unit}', v_recharge #>> '{limits,window,duration,unit}'),
            COALESCE(
                (v_recharge #>> '{limits,window,count}')::integer,
                (v_recharge #>> '{limits,window,duration,count}')::integer,
                1
            ),
            v_recharge #>> '{limits,window,type}',
            COALESCE(v_recharge #>> '{limits,window,timezone}', 'UTC'),
            v_recharge
        );
    END IF;

    IF p_activate THEN
        SELECT activated.status INTO v_status
        FROM bursar.activate_catalog_revision(v_no, p_rollout) AS activated;
    END IF;

    RETURN QUERY
    SELECT v_revision, v_no, v_status;
EXCEPTION
    WHEN invalid_text_representation
       OR numeric_value_out_of_range
       OR not_null_violation
       OR check_violation
       OR foreign_key_violation
    THEN
        RAISE EXCEPTION 'invalid_catalog: %', SQLERRM
            USING ERRCODE = '22023';
END
$$;

-- 2. Revision lookup and activation

-- Project SDK columns only. Forced RLS supplies the entire row filter.
-- A second barrier here would block the active revision partial index.
CREATE VIEW bursar.catalog_history AS
SELECT
    tenant_id,
    id,
    revision_no,
    label,
    status,
    created_at,
    source_document
FROM bursar.catalog_revisions;

-- The host also checks this entry point when verifying its caller roles.
CREATE FUNCTION bursar.active_catalog_revision()
RETURNS bursar.catalog_history
LANGUAGE sql STABLE SECURITY INVOKER SET search_path TO '' AS $$
    SELECT * FROM bursar.catalog_history WHERE status = 'active'
$$;

-- Serialize a tenant's active-revision transition, preserve published history,
-- and make repeated activation stable while still accepting an explicit rollout.
CREATE FUNCTION bursar.activate_catalog_revision(
    p_revision_no bigint,
    p_rollout jsonb DEFAULT '{"plans": {}}'::jsonb
)
RETURNS bursar.catalog_revisions
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_revision bursar.catalog_revisions;
BEGIN
    IF p_revision_no IS NULL
       OR NOT bursar.valid_plan_rollout(p_rollout)
    THEN
        RAISE EXCEPTION 'invalid_catalog_activation'
            USING ERRCODE = '22023';
    END IF;

    PERFORM pg_advisory_xact_lock(
        hashtextextended(
            'bursar.tenant:'
            || bursar.require_tenant_id()::text
            || ':catalog.active',
            0
        )
    );

    SELECT *
    INTO v_revision
    FROM bursar.catalog_revisions
    WHERE revision_no = p_revision_no
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'catalog_revision_not_found'
            USING ERRCODE = '22023';
    END IF;

    IF v_revision.status = 'draft' THEN
        RAISE EXCEPTION 'catalog_revision_not_published'
            USING ERRCODE = '55000';
    END IF;

    IF v_revision.status <> 'active' THEN
        UPDATE bursar.catalog_revisions
        SET status = 'active'
        WHERE id = v_revision.id
        RETURNING * INTO v_revision;
    ELSIF p_rollout IN ('{}'::jsonb, '{"plans": {}}'::jsonb) THEN
        RETURN v_revision;
    END IF;

    PERFORM bursar.schedule_catalog_plan_rollout(v_revision.id, p_rollout);

    RETURN v_revision;
END
$$;

-- 3. Credit expiry resolution

-- Resolve a validated catalog expiry policy against the subject's tenant-visible
-- subscription or plan assignment. This stable helper computes timestamps only;
-- it never mutates balances, lots, or ledger entries.
CREATE FUNCTION bursar.expiry_policy_at(
    p_subject_id uuid,
    p_catalog_revision_id uuid,
    p_policy jsonb,
    p_granted_at timestamptz DEFAULT now(),
    p_subscription_id uuid DEFAULT NULL
)
RETURNS timestamptz
LANGUAGE plpgsql
STABLE
SET search_path TO ''
AS $$
DECLARE
    v_type text := COALESCE(p_policy->>'type', 'never');
    v_unit text;
    v_count integer;
    v_timezone text := 'UTC';
    v_anchor text;
    v_base timestamptz;
    v_expiry timestamptz;
BEGIN
    IF p_subject_id IS NULL
       OR p_catalog_revision_id IS NULL
       OR p_policy IS NULL
       OR jsonb_typeof(p_policy) <> 'object'
       OR p_granted_at IS NULL
       OR NOT pg_catalog.isfinite(p_granted_at)
    THEN
        RAISE EXCEPTION 'invalid_expiry_policy_input'
            USING ERRCODE = '22023';
    END IF;

    IF v_type = 'never' THEN
        RETURN NULL;
    END IF;

    IF v_type = 'fixed_at' THEN
        v_expiry := (p_policy->>'at')::timestamptz;

        IF v_expiry IS NULL OR NOT pg_catalog.isfinite(v_expiry) THEN
            RAISE EXCEPTION 'invalid fixed expiry timestamp'
                USING ERRCODE = '22023';
        END IF;

        RETURN v_expiry;
    END IF;

    IF v_type = 'subscription_end' THEN
        SELECT COALESCE(
            ended_at,
            cancel_at,
            CASE WHEN cancel_at_period_end THEN current_period_end END
        )
        INTO v_expiry
        FROM bursar.billing_subscriptions
        WHERE id = p_subscription_id
          AND subject_id = p_subject_id
          AND catalog_revision_id = p_catalog_revision_id;

        IF v_expiry IS NOT NULL AND NOT pg_catalog.isfinite(v_expiry) THEN
            RAISE EXCEPTION 'subscription expiry timestamp must be finite'
                USING ERRCODE = '22023';
        END IF;

        RETURN v_expiry;
    END IF;

    IF v_type = 'after_grant' THEN
        v_unit := p_policy #>> '{interval,unit}';
        v_count := COALESCE(
            (p_policy #>> '{interval,count}')::integer,
            1
        );
        v_timezone := COALESCE(p_policy->>'timezone', 'UTC');
        -- The first interval begins at the grant itself.
        v_anchor := 'plan_assignment';
        v_base := p_granted_at;
    ELSIF v_type = 'end_of_window' THEN
        v_anchor := p_policy #>> '{window,type}';
        v_timezone := COALESCE(
            p_policy #>> '{window,timezone}',
            'UTC'
        );

        IF v_anchor = 'calendar' THEN
            v_unit := p_policy #>> '{window,unit}';
            v_count := COALESCE(
                (p_policy #>> '{window,count}')::integer,
                1
            );
        ELSIF v_anchor = 'plan_assignment' THEN
            v_unit := p_policy #>> '{window,interval,unit}';
            v_count := COALESCE(
                (p_policy #>> '{window,interval,count}')::integer,
                1
            );

            SELECT assignment.starts_at
            INTO v_base
            FROM bursar.account_plan_assignments AS assignment
            JOIN bursar.credit_accounts AS account
              ON account.id = assignment.account_id
            WHERE account.subject_id = p_subject_id
              AND account.account_kind = 'personal'
              AND assignment.catalog_revision_id = p_catalog_revision_id
              AND assignment.starts_at <= p_granted_at
              AND (
                  assignment.ends_at IS NULL
                  OR assignment.ends_at > p_granted_at
              );

            IF NOT FOUND THEN
                RAISE EXCEPTION
                    'plan assignment required for expiry policy'
                    USING ERRCODE = '22023';
            END IF;
        ELSE
            RAISE EXCEPTION 'unsupported expiry window'
                USING ERRCODE = '22023';
        END IF;
    ELSE
        RAISE EXCEPTION 'unsupported expiry policy: %', v_type
            USING ERRCODE = '22023';
    END IF;

    IF v_unit NOT IN ('day', 'week', 'month', 'year') THEN
        RAISE EXCEPTION 'unsupported expiry interval' USING ERRCODE = '22023';
    END IF;

    -- A multi-month calendar bucket expires at the same boundary as a
    -- quota or allowance with that window, even when granted mid-period.
    SELECT period.window_end INTO v_expiry
    FROM bursar.policy_period_window(
        v_base, v_unit, v_count, v_anchor, v_timezone, p_granted_at
    ) AS period;
    RETURN v_expiry;
EXCEPTION
    WHEN invalid_datetime_format
       OR datetime_field_overflow
       OR numeric_value_out_of_range
    THEN
        RAISE EXCEPTION 'invalid expiry policy timestamp'
            USING ERRCODE = '22023';
END
$$;

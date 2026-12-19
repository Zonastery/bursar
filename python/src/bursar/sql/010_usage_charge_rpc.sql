-- Migration: 010_usage_charge_rpc.sql
-- Purpose: Persist billable and record-only usage with durable replay outcomes.
-- Depends on: Usage/accounting tables through 007_indexes.sql and
--   009_credit_account_rpc.sql.
-- Security: Private helpers run under the caller's tenant policy. SDKs can only
--   reach these writes through the usage and lease RPCs.

-- Pricing is a projection of the immutable receipt. Build the wire format
-- only for delivery or export, never as a second source of accounting data.
CREATE FUNCTION bursar.usage_pricing_snapshot(p_charge bursar.credit_usage_charges)
RETURNS jsonb LANGUAGE sql STABLE SET search_path TO '' AS $$
    SELECT jsonb_build_object(
        'requested', bursar.digest_numeric_text((p_charge).requested),
        'allowance_covered', bursar.digest_numeric_text((p_charge).allowance_covered),
        'charged', bursar.digest_numeric_text((p_charge).charged),
        'billing_disposition', (p_charge).billing_disposition
    )
$$;

-- The receipt supplies all accounting fields for both billable and record-only
-- usage. PostgreSQL keeps a local payload. ClickHouse needs the full payload
-- in the outbox because it is the only copy until delivery.
CREATE FUNCTION bursar.persist_usage_payload(
    p_charge bursar.credit_usage_charges,
    p_subject_id uuid,
    p_backend text,
    p_feature text,
    p_model text,
    p_region text,
    p_measures jsonb,
    p_dimensions jsonb,
    p_metadata jsonb
)
RETURNS void
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_pricing jsonb;
    v_payload jsonb := jsonb_build_object(
        'delivery_required', p_backend = 'clickhouse',
        'tenant_id', p_charge.tenant_id,
        'charge_id', p_charge.id,
        'account_id', p_charge.account_id,
        'event_at', p_charge.event_at,
        'created_at', p_charge.created_at
    );
BEGIN
    p_measures := COALESCE(p_measures, '{}'::jsonb);
    p_metadata := COALESCE(p_metadata, '{}'::jsonb);

    IF p_backend = 'postgres' THEN
        INSERT INTO bursar.usage_charge_payloads(
            charge_id, event_at, measures, feature, model, region, dimensions, metadata
        )
        VALUES (
            p_charge.id, p_charge.event_at, p_measures, p_feature, p_model, p_region, p_dimensions, p_metadata
        );
    ELSE
        v_pricing := bursar.usage_pricing_snapshot(p_charge);
        v_payload := v_payload || v_pricing || jsonb_build_object(
            'subject_id', p_subject_id,
            'operation', p_charge.operation,
            'feature', p_feature,
            'model', p_model,
            'region', p_region,
            'measures', p_measures,
            'dimensions', p_dimensions,
            'metadata', p_metadata,
            'allowance_requested', bursar.digest_numeric_text(p_charge.allowance_requested),
            'catalog_revision_id', p_charge.catalog_revision_id,
            'plan_id', p_charge.plan_id,
            'rate_card_key', p_charge.rate_card_key,
            'pricing_snapshot', v_pricing,
            'ledger_entry_id', p_charge.ledger_entry_id,
            'correction_of_charge_id', p_charge.correction_of_charge_id,
            'idempotency_key', p_charge.idempotency_key,
            'request_digest', encode(p_charge.request_digest, 'hex')
        );
    END IF;

    INSERT INTO bursar.event_outbox(topic, aggregate_type, aggregate_id, idempotency_key, payload)
    VALUES (
        'usage.charge_recorded', 'credit_usage_charge', p_charge.id, 'usage-charge:' || p_charge.id::text, v_payload
    )
    ON CONFLICT (tenant_id, idempotency_key) DO NOTHING;
END
$$;

-- Lock the tenant account, hash canonical exact-numeric request fields, and
-- resolve idempotency before posting any debit. The RPC atomically delegates
-- credit mutation to post_credit, records allowance attribution and usage detail,
-- and emits one stable outbox outcome for either PostgreSQL or ClickHouse storage.

CREATE FUNCTION bursar.charge_usage(
    p_subject_id uuid,
    p_operation text,
    p_requested numeric,
    p_idempotency_key text,
    p_feature text DEFAULT NULL,
    p_model text DEFAULT NULL,
    p_region text DEFAULT NULL,
    p_allowance numeric DEFAULT 0,
    p_metadata jsonb DEFAULT '{}'::jsonb,
    p_allowance_requested numeric DEFAULT NULL,
    p_catalog_revision_id uuid DEFAULT NULL,
    p_plan_id uuid DEFAULT NULL,
    p_rate_card_key text DEFAULT NULL,
    p_minimum_balance numeric DEFAULT NULL,
    p_event_at timestamptz DEFAULT NULL,
    p_measures jsonb DEFAULT '{}'::jsonb,
    p_dimensions jsonb DEFAULT '{}'::jsonb,
    p_allowance_window_id uuid DEFAULT NULL
)
RETURNS TABLE (
    charge_id uuid,
    ledger_entry_id uuid,
    charged numeric,
    allowance_covered numeric,
    replayed boolean,
    error_code text
)
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_account uuid;
    v_backend text := bursar.check_usage_backend();
    v_receipt bursar.credit_usage_charges;
    v_digest bytea;
    v_post record;
    v_id uuid;
    v_ledger_entry uuid;
    v_zero_charge_balance numeric;
    v_revision uuid;
    v_plan uuid;
    v_rate_card text;
    v_ledger_metadata jsonb;
    v_dimensions jsonb;
    v_negative_requested boolean := p_requested < 0;
    v_negative_allowance boolean := p_allowance < 0 OR p_allowance_requested < 0;

BEGIN
    p_allowance_requested := COALESCE(p_allowance_requested, p_allowance);
    p_requested := round(p_requested, 6);
    p_allowance := round(p_allowance, 6);
    p_allowance_requested := round(p_allowance_requested, 6);
    p_minimum_balance := CASE
        WHEN p_minimum_balance IS NULL THEN NULL
        ELSE round(p_minimum_balance, 6)
    END;
    v_dimensions := COALESCE(p_dimensions, '{}'::jsonb)
        || jsonb_strip_nulls(
            jsonb_build_object('model', p_model, 'region', p_region)
        );

    IF p_subject_id IS NULL
       OR p_requested IS NULL
       OR NOT bursar.is_credit_numeric(p_requested)
       OR NOT bursar.is_credit_numeric(p_allowance)
       OR NOT bursar.is_credit_numeric(p_allowance_requested)
       OR v_negative_requested
       OR v_negative_allowance
       OR p_allowance > p_requested
       OR p_allowance_requested < p_allowance
       OR p_allowance_requested > p_requested
       OR (
           p_minimum_balance IS NOT NULL
           AND NOT bursar.is_credit_numeric(p_minimum_balance)
       )
       OR NOT bursar.is_nonempty_bounded_text(p_operation, 255)
       OR NOT bursar.is_nonempty_bounded_text(p_idempotency_key, 255)
       OR (
           p_feature IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_feature, 255)
       )
       OR (
           p_model IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_model, 255)
       )
       OR (
           p_region IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_region, 255)
       )
       OR (
           p_event_at IS NOT NULL
           AND NOT pg_catalog.isfinite(p_event_at)
       )
       OR (p_plan_id IS NOT NULL AND p_catalog_revision_id IS NULL)
       OR (p_plan_id IS NULL AND p_rate_card_key IS NOT NULL)
       OR NOT bursar.is_bounded_json_object(
           COALESCE(p_metadata, '{}'::jsonb),
           1048576
       )
       OR NOT bursar.valid_measure_object(
           COALESCE(p_measures, '{}'::jsonb),
           16384
       )
       OR NOT bursar.valid_dimension_object(
           v_dimensions,
           65536
       )
    THEN
        RETURN QUERY SELECT NULL::uuid,NULL::uuid,0::numeric,0::numeric,false,'invalid_request';
        RETURN;
    END IF;

    v_account := bursar.account_for_subject(p_subject_id);

    SELECT * INTO v_receipt
    FROM bursar.credit_usage_charges
    WHERE account_id = v_account AND idempotency_key = p_idempotency_key
    FOR UPDATE;

    p_event_at := COALESCE(p_event_at, v_receipt.event_at, now());
    v_digest := pg_catalog.sha256(convert_to(jsonb_build_object(
        'operation', p_operation,
        'requested', bursar.digest_numeric_text(p_requested),
        'feature', p_feature,
        'model', p_model,
        'region', p_region,
        'allowance_requested', bursar.digest_numeric_text(p_allowance_requested),
        'allowance_covered', bursar.digest_numeric_text(p_allowance),
        'catalog_revision_id', p_catalog_revision_id,
        'plan_id', p_plan_id,
        'rate_card_key', p_rate_card_key,
        'minimum_balance', bursar.digest_numeric_text(p_minimum_balance),
        'event_at', extract(epoch FROM p_event_at),
        'measures', COALESCE(p_measures, '{}'::jsonb),
        'dimensions', COALESCE(p_dimensions, '{}'::jsonb),
        'metadata', COALESCE(p_metadata, '{}'::jsonb)
    )::text, 'UTF8'));

    IF v_receipt.id IS NOT NULL THEN
        IF v_receipt.request_digest <> v_digest THEN
            RETURN QUERY SELECT NULL::uuid, NULL::uuid, 0::numeric, 0::numeric, false, 'idempotency_conflict';
        ELSE
            RETURN QUERY SELECT v_receipt.id, v_receipt.ledger_entry_id,
                v_receipt.charged::numeric, v_receipt.allowance_covered::numeric, true, NULL::text;
        END IF;
        RETURN;
    END IF;

    IF p_catalog_revision_id IS NOT NULL
       AND p_plan_id IS NOT NULL
    THEN
        SELECT
            plan.catalog_revision_id,
            plan.id,
            plan.rate_card
        INTO v_revision, v_plan, v_rate_card
        FROM bursar.catalog_plans AS plan
        WHERE plan.catalog_revision_id = p_catalog_revision_id
          AND plan.id = p_plan_id;

        IF NOT FOUND
           OR (
               p_rate_card_key IS NOT NULL
               AND p_rate_card_key <> v_rate_card
           )
        THEN
            RETURN QUERY
            SELECT
                NULL::uuid,
                NULL::uuid,
                0::numeric,
                0::numeric,
                false,
                'invalid_plan_context';
            RETURN;
        END IF;
    ELSIF p_catalog_revision_id IS NOT NULL THEN
        SELECT revision.id
        INTO v_revision
        FROM bursar.catalog_revisions AS revision
        WHERE revision.id = p_catalog_revision_id;

        IF NOT FOUND THEN
            RETURN QUERY
            SELECT
                NULL::uuid,
                NULL::uuid,
                0::numeric,
                0::numeric,
                false,
                'invalid_plan_context';
            RETURN;
        END IF;
    ELSE
        SELECT
            assignment.catalog_revision_id,
            assignment.plan_id,
            plan.rate_card
        INTO v_revision,v_plan,v_rate_card
        FROM bursar.account_plan_assignments AS assignment
        JOIN bursar.catalog_plans AS plan
          ON plan.id=assignment.plan_id
         AND plan.catalog_revision_id=assignment.catalog_revision_id
        WHERE assignment.account_id=v_account
          AND assignment.starts_at<=p_event_at
          AND (assignment.ends_at IS NULL OR assignment.ends_at>p_event_at);
    END IF;

    v_id := bursar.uuid_v7();
    v_ledger_metadata := jsonb_strip_nulls(jsonb_build_object(
        'usage_charge_id', v_id,
        'billing_disposition', 'billable',
        'feature', p_feature,
        'model', p_model,
        'region', p_region,
        'plan_id', v_plan,
        'rate_card_key', v_rate_card
    ));

    IF p_requested-p_allowance > 0 THEN
        SELECT *
        INTO v_post
        FROM bursar.post_credit(
            p_subject_id,
            'usage',
            -(p_requested-p_allowance),
            p_operation,
            'usage-ledger:' || v_id::text,
            v_ledger_metadata,
            'default',
            v_revision,
            NULL,
            p_minimum_balance
        );

        IF v_post.error_code IS NOT NULL THEN
            RETURN QUERY SELECT NULL::uuid, NULL::uuid, 0::numeric, 0::numeric, false, v_post.error_code;
            RETURN;
        END IF;

        v_ledger_entry := v_post.entry_id;
    ELSE
        SELECT state.balance INTO STRICT v_zero_charge_balance
        FROM bursar.get_credit_state(p_subject_id) AS state;
    END IF;

    PERFORM set_config('bursar.mutation_context','internal',true);

    INSERT INTO bursar.credit_usage_charges(
        id,account_id,operation,event_at,requested,charged,
        allowance_requested,allowance_covered,allowance_window_id,billing_disposition,
        catalog_revision_id,plan_id,rate_card_key,ledger_entry_id,zero_charge_balance,
        idempotency_key,request_digest
    )
    VALUES(
        v_id,v_account,p_operation,p_event_at,
        p_requested,p_requested-p_allowance,
        p_allowance_requested,p_allowance,p_allowance_window_id,'billable',v_revision,v_plan,v_rate_card,
        v_ledger_entry,v_zero_charge_balance,p_idempotency_key,v_digest
    )
    RETURNING * INTO v_receipt;

    PERFORM bursar.persist_usage_payload(
        v_receipt, p_subject_id, v_backend, p_feature, p_model, p_region, p_measures, v_dimensions, p_metadata
    );

    RETURN QUERY SELECT v_id, v_ledger_entry, p_requested - p_allowance, p_allowance, false, NULL::text;
END
$$;

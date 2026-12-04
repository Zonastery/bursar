-- Migration: 010_usage_charge_rpc.sql
-- Purpose: Persist billable and record-only usage with durable replay outcomes.
-- Depends on: Usage/accounting tables through 007_indexes.sql and
--   009_credit_account_rpc.sql.
-- Security: SECURITY DEFINER RPCs bind through tenant-scoped accounts, lock the
--   account before replay checks, and open internal mutation context only locally.

-- Persist billable and record-only usage with durable replay outcomes.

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
    p_dimensions jsonb DEFAULT '{}'::jsonb
)
RETURNS TABLE (
    charge_id uuid,
    ledger_entry_id uuid,
    charged numeric,
    allowance_covered numeric,
    replayed boolean,
    error_code text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_account uuid;
 v_tenant uuid;
 v_subject uuid;
 v_existing bursar.credit_usage_charges;
 v_digest bytea;
 v_post record;
 v_id uuid;
 v_ledger_entry uuid;
 v_revision uuid;
 v_plan uuid;
 v_rate_card text;
 v_ledger_metadata jsonb;
 v_dimensions jsonb;
 v_negative_requested boolean := p_requested < 0;
 v_negative_allowance boolean := p_allowance < 0 OR p_allowance_requested < 0;

BEGIN
    PERFORM bursar.current_usage_backend();
    p_allowance_requested:=COALESCE(p_allowance_requested,p_allowance);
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
       OR NOT bursar.is_nonempty_text(p_operation)
       OR NOT bursar.is_bounded_text(p_operation, 255)
       OR NOT bursar.is_nonempty_text(p_idempotency_key)
       OR NOT bursar.is_bounded_text(p_idempotency_key, 255)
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

    v_account:=bursar.account_for_subject(p_subject_id);

  SELECT account.tenant_id, account.subject_id
  INTO v_tenant, v_subject
  FROM bursar.credit_accounts AS account
  WHERE account.id = v_account
  FOR UPDATE;

  SELECT * INTO v_existing FROM bursar.credit_usage_charges WHERE account_id=v_account AND idempotency_key=p_idempotency_key FOR UPDATE;

  IF FOUND THEN
      p_event_at := COALESCE(p_event_at, v_existing.event_at);
      v_digest:=extensions.digest(convert_to(jsonb_build_object('operation',p_operation,'requested',bursar.digest_numeric_text(p_requested),'feature',p_feature,'model',p_model,'region',p_region,'allowance_requested',bursar.digest_numeric_text(p_allowance_requested),'allowance_covered',bursar.digest_numeric_text(p_allowance),'catalog_revision_id',p_catalog_revision_id,'plan_id',p_plan_id,'rate_card_key',p_rate_card_key,'minimum_balance',bursar.digest_numeric_text(p_minimum_balance),'event_at',p_event_at,'measures',COALESCE(p_measures,'{}'::jsonb),'dimensions',COALESCE(p_dimensions,'{}'::jsonb),'metadata',COALESCE(p_metadata,'{}'::jsonb))::text,'UTF8'),'sha256');
      IF v_existing.request_digest<>v_digest THEN RETURN QUERY SELECT NULL::uuid,NULL::uuid,0::numeric,0::numeric,false,'idempotency_conflict';
 ELSE RETURN QUERY SELECT v_existing.id,v_existing.ledger_entry_id,v_existing.charged::numeric,v_existing.allowance_covered::numeric,true,NULL::text;
 END IF;
 RETURN;
 END IF;

    p_event_at := COALESCE(p_event_at, now());
    v_digest:=extensions.digest(convert_to(jsonb_build_object('operation',p_operation,'requested',bursar.digest_numeric_text(p_requested),'feature',p_feature,'model',p_model,'region',p_region,'allowance_requested',bursar.digest_numeric_text(p_allowance_requested),'allowance_covered',bursar.digest_numeric_text(p_allowance),'catalog_revision_id',p_catalog_revision_id,'plan_id',p_plan_id,'rate_card_key',p_rate_card_key,'minimum_balance',bursar.digest_numeric_text(p_minimum_balance),'event_at',p_event_at,'measures',COALESCE(p_measures,'{}'::jsonb),'dimensions',COALESCE(p_dimensions,'{}'::jsonb),'metadata',COALESCE(p_metadata,'{}'::jsonb))::text,'UTF8'),'sha256');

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

        IF v_post.error_code IS NOT NULL THEN RETURN QUERY SELECT NULL::uuid,NULL::uuid,0::numeric,0::numeric,false,v_post.error_code;
 RETURN;
 END IF;

        v_ledger_entry:=v_post.entry_id;

    END IF;

    PERFORM set_config('bursar.mutation_context','internal',true);

    INSERT INTO bursar.credit_usage_charges(
        id,account_id,operation,event_at,requested,charged,
        allowance_requested,allowance_covered,billing_disposition,
        catalog_revision_id,plan_id,rate_card_key,ledger_entry_id,idempotency_key,
        request_digest
    )
    VALUES(
        v_id,v_account,p_operation,p_event_at,
        p_requested,p_requested-p_allowance,
        p_allowance_requested,p_allowance,'billable',v_revision,v_plan,v_rate_card,
        v_ledger_entry,p_idempotency_key,v_digest
    );

    IF bursar.current_usage_backend() = 'postgres' THEN
        INSERT INTO bursar.usage_charge_payloads(
            charge_id,
            event_at,
            measures,
            feature,
            model,
            region,
            dimensions,
            metadata,
            pricing_snapshot
        )
        VALUES(
            v_id,
            p_event_at,
            COALESCE(p_measures, '{}'::jsonb),
            p_feature,
            p_model,
            p_region,
            v_dimensions,
            COALESCE(p_metadata, '{}'::jsonb),
            jsonb_build_object(
                'requested', bursar.digest_numeric_text(p_requested),
                'allowance_covered', bursar.digest_numeric_text(p_allowance),
                'charged', bursar.digest_numeric_text(p_requested - p_allowance),
                'billing_disposition', 'billable'
            )
        );
    END IF;

    -- ClickHouse mode stages the complete immutable export because the outbox
    -- is the only detailed usage copy kept in PostgreSQL. PostgreSQL mode
    -- retains only the compact notification that existing consumers expect.
    INSERT INTO bursar.event_outbox(
        topic,
        aggregate_type,
        aggregate_id,
        idempotency_key,
        payload
    )
    VALUES(
        'usage.charge_recorded',
        'credit_usage_charge',
        v_id,
        'usage-charge:' || v_id::text,
        CASE bursar.current_usage_backend()
            WHEN 'clickhouse' THEN jsonb_build_object(
                'delivery_required', true,
                'tenant_id', v_tenant,
                'charge_id', v_id,
                'account_id', v_account,
                'subject_id', v_subject,
                'operation', p_operation,
                'feature', p_feature,
                'model', p_model,
                'region', p_region,
                'measures', COALESCE(p_measures, '{}'::jsonb),
                'dimensions', v_dimensions,
                'metadata', COALESCE(p_metadata, '{}'::jsonb),
                'requested', bursar.digest_numeric_text(p_requested),
                'charged', bursar.digest_numeric_text(p_requested - p_allowance),
                'allowance_requested', bursar.digest_numeric_text(p_allowance_requested),
                'allowance_covered', bursar.digest_numeric_text(p_allowance),
                'billing_disposition', 'billable',
                'catalog_revision_id', v_revision,
                'plan_id', v_plan,
                'rate_card_key', v_rate_card,
                'pricing_snapshot', jsonb_build_object(
                    'requested', bursar.digest_numeric_text(p_requested),
                    'allowance_covered', bursar.digest_numeric_text(p_allowance),
                    'charged', bursar.digest_numeric_text(p_requested - p_allowance),
                    'billing_disposition', 'billable'
                ),
                'ledger_entry_id', v_ledger_entry,
                'correction_of_charge_id', NULL,
                'idempotency_key', p_idempotency_key,
                'request_digest', encode(v_digest, 'hex'),
                'event_at', p_event_at,
                'created_at', now()
            )
            ELSE jsonb_build_object(
                'delivery_required', false,
                'tenant_id', v_tenant,
                'charge_id', v_id,
                'account_id', v_account,
                'event_at', p_event_at,
                'created_at', now()
            )
        END
    )
    ON CONFLICT (tenant_id, idempotency_key) DO NOTHING;

    RETURN QUERY SELECT v_id,v_ledger_entry,p_requested-p_allowance,p_allowance,false,NULL::text;

END $$;

-- 2. Record-only usage attribution

-- Append a priced record-only usage receipt without another account debit or
-- allowance consumption, including usage billed by an external system. Account
-- locking fences concurrent first attempts; identical digests replay and divergent
-- payloads conflict.
CREATE FUNCTION bursar.record_usage(
    p_subject_id uuid,
    p_operation text,
    p_requested numeric,
    p_idempotency_key text,
    p_feature text DEFAULT NULL,
    p_model text DEFAULT NULL,
    p_region text DEFAULT NULL,
    p_metadata jsonb DEFAULT '{}'::jsonb,
    p_measures jsonb DEFAULT '{}'::jsonb,
    p_dimensions jsonb DEFAULT '{}'::jsonb,
    p_expected_plan_id uuid DEFAULT NULL,
    p_expected_revision_no bigint DEFAULT NULL
)
RETURNS TABLE (
    charge_id uuid,
    requested numeric,
    ledger_entry_id uuid,
    charged numeric,
    allowance_covered numeric,
    replayed boolean,
    error_code text
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_account uuid;
    v_tenant uuid;
    v_subject uuid;
    v_existing bursar.credit_usage_charges;
    v_digest bytea;
    v_id uuid;
    v_revision uuid;
    v_plan uuid;
    v_rate_card text;
    v_event_at timestamptz := now();
    v_dimensions jsonb;
    v_negative_requested boolean := p_requested < 0;
BEGIN
    PERFORM bursar.current_usage_backend();
    p_requested := round(p_requested, 6);
    v_dimensions := COALESCE(p_dimensions, '{}'::jsonb)
        || jsonb_strip_nulls(
            jsonb_build_object('model', p_model, 'region', p_region)
        );

    IF p_subject_id IS NULL
       OR p_requested IS NULL
       OR NOT bursar.is_credit_numeric(p_requested)
       OR v_negative_requested
       OR NOT bursar.is_nonempty_text(p_operation)
       OR NOT bursar.is_bounded_text(p_operation, 255)
       OR NOT bursar.is_nonempty_text(p_idempotency_key)
       OR NOT bursar.is_bounded_text(p_idempotency_key, 255)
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
        RETURN QUERY
        SELECT
            NULL::uuid,
            0::numeric,
            NULL::uuid,
            0::numeric,
            0::numeric,
            false,
            'invalid_request'::text;
        RETURN;
    END IF;

    IF p_expected_revision_no IS NOT NULL THEN
        PERFORM pg_advisory_xact_lock_shared(hashtextextended(
            'bursar.tenant:' || bursar.require_tenant_id()::text || ':catalog.active', 0
        ));
    END IF;
    v_account := bursar.account_for_subject(p_subject_id);
    v_digest := extensions.digest(
        convert_to(
            jsonb_build_object(
                'billing_disposition', 'record_only',
                'operation', p_operation,
                'requested', bursar.digest_numeric_text(p_requested),
                'feature', p_feature,
                'model', p_model,
                'region', p_region,
                'measures', COALESCE(p_measures, '{}'::jsonb),
                'dimensions', COALESCE(p_dimensions, '{}'::jsonb),
                'metadata', COALESCE(p_metadata, '{}'::jsonb)
            )::text,
            'UTF8'
        ),
        'sha256'
    );

    SELECT account.tenant_id, account.subject_id
    INTO v_tenant, v_subject
    FROM bursar.credit_accounts AS account
    WHERE account.id = v_account
    FOR UPDATE;

    SELECT *
    INTO v_existing
    FROM bursar.credit_usage_charges AS charge
    WHERE charge.account_id = v_account
      AND charge.idempotency_key = p_idempotency_key
    FOR UPDATE;

    IF FOUND THEN
        IF v_existing.request_digest <> v_digest THEN
            RETURN QUERY
            SELECT
                NULL::uuid,
                0::numeric,
                NULL::uuid,
                0::numeric,
                0::numeric,
                false,
                'idempotency_conflict'::text;
        ELSE
            RETURN QUERY
            SELECT
                v_existing.id,
                v_existing.requested::numeric,
                v_existing.ledger_entry_id,
                v_existing.charged::numeric,
                v_existing.allowance_covered::numeric,
                true,
                NULL::text;
        END IF;
        RETURN;
    END IF;

    v_event_at := clock_timestamp();
    SELECT
        assignment.catalog_revision_id,
        assignment.plan_id,
        plan.rate_card
    INTO v_revision, v_plan, v_rate_card
    FROM bursar.account_plan_assignments AS assignment
    JOIN bursar.catalog_plans AS plan
      ON plan.id = assignment.plan_id
     AND plan.catalog_revision_id = assignment.catalog_revision_id
    WHERE assignment.account_id = v_account
      AND assignment.starts_at <= v_event_at
      AND (
          assignment.ends_at IS NULL
          OR assignment.ends_at > v_event_at
      )
    FOR SHARE OF assignment;

    IF p_expected_revision_no IS NOT NULL AND (
        v_plan IS DISTINCT FROM p_expected_plan_id OR NOT EXISTS (
            SELECT 1 FROM bursar.catalog_revisions AS revision
            WHERE revision.revision_no = p_expected_revision_no
              AND revision.id = COALESCE(v_revision,
                  (SELECT active.id FROM bursar.catalog_revisions AS active WHERE active.status = 'active'))
        )
    ) THEN
        RAISE EXCEPTION 'stale_quote' USING ERRCODE = 'PZ003';
    END IF;

    IF p_expected_revision_no IS NOT NULL AND v_plan IS NULL THEN
        SELECT revision.id INTO v_revision
        FROM bursar.catalog_revisions AS revision
        WHERE revision.revision_no = p_expected_revision_no
          AND revision.status = 'active';
    END IF;

    PERFORM set_config('bursar.mutation_context', 'internal', true);

    INSERT INTO bursar.credit_usage_charges(
        account_id,
        operation,
        event_at,
        requested,
        charged,
        allowance_requested,
        allowance_covered,
        billing_disposition,
        catalog_revision_id,
        plan_id,
        rate_card_key,
        ledger_entry_id,
        idempotency_key,
        request_digest
    )
    VALUES(
        v_account,
        p_operation,
        v_event_at,
        p_requested,
        0,
        0,
        0,
        'record_only',
        v_revision,
        v_plan,
        v_rate_card,
        NULL,
        p_idempotency_key,
        v_digest
    )
    RETURNING id INTO v_id;

    IF bursar.current_usage_backend() = 'postgres' THEN
        INSERT INTO bursar.usage_charge_payloads(
            charge_id,
            event_at,
            measures,
            feature,
            model,
            region,
            dimensions,
            metadata,
            pricing_snapshot
        )
        VALUES(
            v_id,
            v_event_at,
            COALESCE(p_measures, '{}'::jsonb),
            p_feature,
            p_model,
            p_region,
            v_dimensions,
            COALESCE(p_metadata, '{}'::jsonb),
            jsonb_build_object(
                'requested', bursar.digest_numeric_text(p_requested),
                'allowance_covered', '0',
                'charged', '0',
                'billing_disposition', 'record_only'
            )
        );
    END IF;

    INSERT INTO bursar.event_outbox(
        topic,
        aggregate_type,
        aggregate_id,
        idempotency_key,
        payload
    )
    VALUES(
        'usage.charge_recorded',
        'credit_usage_charge',
        v_id,
        'usage-charge:' || v_id::text,
        CASE bursar.current_usage_backend()
            WHEN 'clickhouse' THEN jsonb_build_object(
                'delivery_required', true,
                'tenant_id', v_tenant,
                'charge_id', v_id,
                'account_id', v_account,
                'subject_id', v_subject,
                'operation', p_operation,
                'feature', p_feature,
                'model', p_model,
                'region', p_region,
                'measures', COALESCE(p_measures, '{}'::jsonb),
                'dimensions', v_dimensions,
                'metadata', COALESCE(p_metadata, '{}'::jsonb),
                'requested', bursar.digest_numeric_text(p_requested),
                'charged', '0',
                'allowance_requested', '0',
                'allowance_covered', '0',
                'billing_disposition', 'record_only',
                'catalog_revision_id', v_revision,
                'plan_id', v_plan,
                'rate_card_key', v_rate_card,
                'pricing_snapshot', jsonb_build_object(
                    'requested', bursar.digest_numeric_text(p_requested),
                    'allowance_covered', '0',
                    'charged', '0',
                    'billing_disposition', 'record_only'
                ),
                'ledger_entry_id', NULL,
                'correction_of_charge_id', NULL,
                'idempotency_key', p_idempotency_key,
                'request_digest', encode(v_digest, 'hex'),
                'event_at', v_event_at,
                'created_at', now()
            )
            ELSE jsonb_build_object(
                'delivery_required', false,
                'tenant_id', v_tenant,
                'charge_id', v_id,
                'account_id', v_account,
                'event_at', v_event_at,
                'created_at', now()
            )
        END
    )
    ON CONFLICT (tenant_id, idempotency_key) DO NOTHING;

    RETURN QUERY
    SELECT
        v_id,
        p_requested,
        NULL::uuid,
        0::numeric,
        0::numeric,
        false,
        NULL::text;
END
$$;

-- Migration: 016_operation_charge_rpc.sql
-- Purpose: Orchestrate plan-aware operation charging and quota attribution.
-- Depends on: 009_credit_account_rpc.sql, 010_usage_charge_rpc.sql, and policy,
--   allowance, quota, and lease helpers through 015_policy_window_rpc.sql.
-- Security: SECURITY DEFINER binds through the tenant account, locks it before
--   admission, and delegates all ledger mutation to the canonical posting RPCs.

-- Orchestrate plan-aware operation charging and quota attribution.

-- Lock the tenant account before replay, plan, entitlement, quota, allowance,
-- lease-hold, and exact-credit calculations. The stored usage request remains the
-- idempotency authority; blocked quota events may record denied admission, while
-- usage and threshold quota events follow only successful non-replayed charges.

CREATE FUNCTION bursar.charge_usage_for_operation(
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
    ledger_entry_id uuid,
    charged numeric,
    allowance_covered numeric,
    replayed boolean,
    error_code text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_account uuid;
    v_assignment record;
    v_allowance_start timestamptz;
    v_allowance_end timestamptz;
    v_free numeric := 0;
    v_allowance_used numeric := 0;
    v_allowance_reserved numeric := 0;
    v_result record;
    v_existing record;
    v_has_assignment boolean := false;
    v_quota_error text;
    v_event_at timestamptz := now();
    v_replay_metadata jsonb;
    v_quote_revision uuid;
    v_negative_requested boolean := p_requested < 0;
BEGIN
    p_requested := round(p_requested, 6);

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
           COALESCE(p_dimensions, '{}'::jsonb),
           65536
       )
    THEN
        RETURN QUERY
        SELECT
            NULL::uuid,
            NULL::uuid,
            0::numeric,
            0::numeric,
            false,
            'invalid_request';
        RETURN;
    END IF;

    -- Activation takes the same tenant lock before scheduling plan rollout.
    -- Guarded quotes take it before the account lock to preserve lock order.
    IF p_expected_revision_no IS NOT NULL THEN
        PERFORM pg_advisory_xact_lock_shared(hashtextextended(
            'bursar.tenant:' || bursar.require_tenant_id()::text || ':catalog.active', 0
        ));
    END IF;

    v_account := bursar.account_for_subject(p_subject_id);

    -- One account lock serializes allowance consumption, rolling-window
    -- calculations, lease holds, and the resulting credit debit.
    PERFORM 1
    FROM bursar.credit_accounts
    WHERE id = v_account
    FOR UPDATE;

    SELECT
        c.allowance_requested,
        c.allowance_covered,
        c.event_at,
        c.plan_id,
        c.catalog_revision_id,
        allowance.allowance_key,
        allowance.window_start,
        allowance.window_end
    INTO v_existing
    FROM bursar.credit_usage_charges AS c
    LEFT JOIN LATERAL (
        SELECT
            allowance_window.allowance_key,
            allowance_window.window_start,
            allowance_window.window_end
        FROM bursar.allowance_windows AS allowance_window
        WHERE allowance_window.account_id = c.account_id
          AND allowance_window.plan_id = c.plan_id
          AND allowance_window.catalog_revision_id = c.catalog_revision_id
          AND allowance_window.allowance_key = '__included_credits__'
          AND c.event_at >= allowance_window.window_start
          AND c.event_at < allowance_window.window_end
        ORDER BY allowance_window.window_start DESC, allowance_window.id
        LIMIT 1
    ) AS allowance ON true
    WHERE c.account_id = v_account
      AND c.idempotency_key = p_idempotency_key;

    IF FOUND THEN
        v_replay_metadata := COALESCE(p_metadata, '{}'::jsonb);
        IF v_existing.allowance_key IS NOT NULL THEN
            v_replay_metadata := v_replay_metadata || jsonb_build_object(
                '_bursar_allowance_window',
                jsonb_build_object(
                    'allowance_key', v_existing.allowance_key,
                    'window_start', v_existing.window_start,
                    'window_end', v_existing.window_end,
                    'allowance_requested', bursar.digest_numeric_text(
                        v_existing.allowance_requested
                    )
                )
            );
        END IF;

        SELECT *
        INTO v_result
        FROM bursar.charge_usage(
            p_subject_id,
            p_operation,
            p_requested,
            p_idempotency_key,
            p_feature,
            p_model,
            p_region,
            v_existing.allowance_covered,
            v_replay_metadata,
            v_existing.allowance_requested,
            p_catalog_revision_id => CASE WHEN v_existing.plan_id IS NULL
                THEN v_existing.catalog_revision_id ELSE NULL END,
            p_event_at => v_existing.event_at,
            p_measures => COALESCE(p_measures, '{}'::jsonb),
            p_dimensions => COALESCE(p_dimensions, '{}'::jsonb)
        );

        RETURN QUERY
        SELECT
            v_result.charge_id,
            v_result.ledger_entry_id,
            v_result.charged,
            v_result.allowance_covered,
            v_result.replayed,
            v_result.error_code;
        RETURN;
    END IF;

    v_event_at := clock_timestamp();
    SELECT
        a.plan_id,
        a.catalog_revision_id,
        a.starts_at,
        p.credit_allowance_amount,
        p.credit_allowance_priority,
        p.credit_allowance_reset_unit,
        p.credit_allowance_reset_count,
        p.credit_allowance_reset_anchor,
        p.credit_allowance_reset_timezone,
        p.allowed_operations,
        p.definition->'allowed_operations' AS operation_access,
        p.definition->'credit_allowance' AS credit_allowance_policy
    INTO v_assignment
    FROM bursar.account_plan_assignments AS a
    JOIN bursar.catalog_plans AS p
      ON p.id = a.plan_id
     AND p.catalog_revision_id = a.catalog_revision_id
    WHERE a.account_id = v_account
      AND a.starts_at <= v_event_at
      AND (a.ends_at IS NULL OR a.ends_at > v_event_at)
    FOR SHARE OF a;

    v_has_assignment := FOUND;

    IF p_expected_revision_no IS NOT NULL AND (
        (CASE WHEN v_has_assignment THEN v_assignment.plan_id ELSE NULL END)
            IS DISTINCT FROM p_expected_plan_id
        OR NOT EXISTS (
            SELECT 1 FROM bursar.catalog_revisions AS revision
            WHERE revision.revision_no = p_expected_revision_no
              AND revision.id = CASE WHEN v_has_assignment
                  THEN v_assignment.catalog_revision_id
                  ELSE (SELECT active.id FROM bursar.catalog_revisions AS active
                        WHERE active.status = 'active') END
        )
    ) THEN
        RAISE EXCEPTION 'stale_quote' USING ERRCODE = 'PZ003';
    END IF;

    IF p_expected_revision_no IS NOT NULL AND NOT v_has_assignment THEN
        SELECT revision.id INTO v_quote_revision
        FROM bursar.catalog_revisions AS revision
        WHERE revision.revision_no = p_expected_revision_no
          AND revision.status = 'active';
    END IF;

    IF v_has_assignment
       AND COALESCE(v_assignment.operation_access <> '"all"'::jsonb, true)
       AND NOT p_operation = ANY(v_assignment.allowed_operations)
    THEN
        RETURN QUERY
        SELECT
            NULL::uuid,
            NULL::uuid,
            0::numeric,
            0::numeric,
            false,
            'operation_not_allowed';
        RETURN;
    END IF;

    IF p_feature IS NOT NULL
       AND NOT bursar.subject_has_entitlement(
           p_subject_id,
           p_feature,
           now()
       )
    THEN
        RETURN QUERY
        SELECT
            NULL::uuid,
            NULL::uuid,
            0::numeric,
            0::numeric,
            false,
            'feature_not_entitled';
        RETURN;
    END IF;

    IF v_has_assignment THEN
        v_quota_error := bursar.check_operation_quotas(
            v_account,
            v_assignment.plan_id,
            v_assignment.catalog_revision_id,
            p_operation,
            COALESCE(p_measures, '{}'::jsonb),
            p_idempotency_key
        );
        IF v_quota_error IS NOT NULL THEN
            RETURN QUERY
            SELECT
                NULL::uuid,
                NULL::uuid,
                0::numeric,
                0::numeric,
                false,
                v_quota_error;
            RETURN;
        END IF;
    END IF;

    IF v_has_assignment
       AND v_assignment.credit_allowance_amount IS NOT NULL
    THEN
        SELECT window_start, window_end
        INTO v_allowance_start, v_allowance_end
        FROM bursar.policy_period_window(
            v_assignment.starts_at,
            v_assignment.credit_allowance_reset_unit,
            v_assignment.credit_allowance_reset_count,
            v_assignment.credit_allowance_reset_anchor,
            v_assignment.credit_allowance_reset_timezone
        );

        IF v_assignment.credit_allowance_reset_anchor = 'rolling' THEN
            SELECT COALESCE(sum(charge.allowance_covered), 0)
            INTO v_allowance_used
            FROM bursar.credit_usage_charges AS charge
            WHERE charge.account_id = v_account
              AND charge.plan_id = v_assignment.plan_id
              AND charge.catalog_revision_id =
                  v_assignment.catalog_revision_id
              AND charge.event_at > v_allowance_start
              AND charge.event_at <= v_allowance_end;

            SELECT COALESCE(sum(lease.reserved_allowance), 0)
            INTO v_allowance_reserved
            FROM bursar.credit_leases AS lease
            WHERE lease.account_id = v_account
              AND lease.plan_id = v_assignment.plan_id
              AND lease.catalog_revision_id =
                  v_assignment.catalog_revision_id
              AND lease.status = 'active'
              AND lease.expires_at > now();

            v_free := least(
                p_requested,
                greatest(
                    v_assignment.credit_allowance_amount
                        - v_allowance_used
                        - v_allowance_reserved,
                    0
                )
            );
        ELSE
            INSERT INTO bursar.allowance_windows(
                account_id,
                plan_id,
                catalog_revision_id,
                allowance_key,
                window_start,
                window_end,
                period_unit,
                period_count,
                period_anchor,
                period_timezone,
                allowance,
                policy_snapshot
            )
            VALUES(
                v_account,
                v_assignment.plan_id,
                v_assignment.catalog_revision_id,
                '__included_credits__',
                v_allowance_start,
                v_allowance_end,
                v_assignment.credit_allowance_reset_unit,
                v_assignment.credit_allowance_reset_count,
                v_assignment.credit_allowance_reset_anchor,
                v_assignment.credit_allowance_reset_timezone,
                v_assignment.credit_allowance_amount,
                v_assignment.credit_allowance_policy
            )
            ON CONFLICT (
                account_id,
                plan_id,
                catalog_revision_id,
                allowance_key,
                window_start,
                window_end
            ) DO NOTHING;

            SELECT least(
                p_requested,
                greatest(allowance - reserved - consumed, 0)
            )
            INTO v_free
            FROM bursar.allowance_windows
            WHERE account_id = v_account
              AND plan_id = v_assignment.plan_id
              AND catalog_revision_id =
                  v_assignment.catalog_revision_id
              AND allowance_key = '__included_credits__'
              AND window_start = v_allowance_start
              AND window_end = v_allowance_end
            FOR UPDATE;
        END IF;
    END IF;

    IF v_has_assignment AND v_free > 0 THEN
        v_free := least(
            v_free,
            greatest(
                p_requested - bursar.available_credit_before_priority(
                    v_account,
                    v_assignment.credit_allowance_priority
                ),
                0
            )
        );
    END IF;

    IF v_free > 0 THEN
        IF v_assignment.credit_allowance_reset_anchor = 'rolling' THEN
            SELECT *
            INTO v_result
            FROM bursar.charge_usage(
                p_subject_id,
                p_operation,
                p_requested,
                p_idempotency_key,
                p_feature,
                p_model,
                p_region,
                v_free,
                p_metadata,
                v_free,
                p_event_at => v_event_at,
                p_measures => COALESCE(p_measures, '{}'::jsonb),
                p_dimensions => COALESCE(p_dimensions, '{}'::jsonb)
            );
        ELSE
            SELECT *
            INTO v_result
            FROM bursar.charge_usage_with_window(
                p_subject_id,
                p_operation,
                p_requested,
                p_idempotency_key,
                '__included_credits__',
                v_allowance_start,
                v_allowance_end,
                v_free,
                p_model,
                p_region,
                p_metadata,
                p_feature,
                COALESCE(p_measures, '{}'::jsonb),
                COALESCE(p_dimensions, '{}'::jsonb)
            );
        END IF;
    ELSE
        SELECT *
        INTO v_result
        FROM bursar.charge_usage(
            p_subject_id,
            p_operation,
            p_requested,
            p_idempotency_key,
            p_feature,
            p_model,
            p_region,
            0,
            p_metadata,
            0,
            p_catalog_revision_id => v_quote_revision,
            p_event_at => v_event_at,
            p_measures => COALESCE(p_measures, '{}'::jsonb),
            p_dimensions => COALESCE(p_dimensions, '{}'::jsonb)
        );
    END IF;

    IF v_result.error_code IS NOT NULL THEN
        RETURN QUERY
        SELECT
            v_result.charge_id,
            v_result.ledger_entry_id,
            v_result.charged,
            v_result.allowance_covered,
            v_result.replayed,
            v_result.error_code;
        RETURN;
    END IF;

    IF v_has_assignment AND NOT v_result.replayed THEN
        SELECT event_at
        INTO v_event_at
        FROM bursar.credit_usage_charges
        WHERE id = v_result.charge_id;

        PERFORM bursar.record_operation_quotas(
            v_account,
            v_assignment.plan_id,
            v_assignment.catalog_revision_id,
            p_operation,
            COALESCE(p_measures, '{}'::jsonb),
            v_result.charge_id,
            p_idempotency_key,
            v_event_at,
            jsonb_build_object(
                'usage_charge_id', v_result.charge_id,
                'source', 'usage_charge'
            )
        );
    END IF;

    RETURN QUERY
    SELECT
        v_result.charge_id,
        v_result.ledger_entry_id,
        v_result.charged,
        v_result.allowance_covered,
        v_result.replayed,
        v_result.error_code;
END
$$;

-- Migration: 016_operation_lease_rpc.sql
-- Purpose: Expose the plan-aware operation lease entry point.
-- Depends on: 013_lease_capacity_rpc.sql and 014_policy_window_rpc.sql.
-- Security: Tenant-scoped admission locks the account before capacity checks.
--   Callers provide quote expectations. The database resolves the policy.

-- Lock the tenant account before replay, policy, headroom, allowance, quota, and
-- concurrency checks. The key identifies one operation across retries.
CREATE FUNCTION bursar.create_lease_for_operation(
    p_subject_id uuid,
    p_operation text,
    p_estimate numeric,
    p_idempotency_key text,
    p_ttl interval DEFAULT interval '10 minutes',
    p_metadata jsonb DEFAULT '{}'::jsonb,
    p_feature text DEFAULT null,
    p_measures jsonb DEFAULT '{}'::jsonb,
    p_dimensions jsonb DEFAULT '{}'::jsonb,
    p_expected_plan_id uuid DEFAULT null,
    p_expected_revision_no bigint DEFAULT null
)
RETURNS TABLE (
    lease_id uuid,
    status bursar.lease_status,
    reserved_amount numeric,
    error_code text,
    expires_at timestamptz,
    minimum_balance numeric,
    available numeric,
    reserved_total numeric
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_account uuid;
    v_existing bursar.credit_leases;
    v_policy record;
    v_plan bursar.catalog_plans;
    v_balance numeric;
    v_expired numeric;
    v_reserved numeric;
    v_credit_estimate numeric;
    v_allowance_reserved numeric := 0;
    v_allowance_remaining numeric := 0;
    v_allowance_window_id uuid;
    v_revision uuid;
    v_plan_id uuid;
    v_lease bursar.credit_leases;
    v_max_concurrent integer;
    v_active_count bigint;
    v_minimum_balance numeric := 0;
    v_at timestamptz;
    v_expires_at timestamptz;
    v_negative_estimate boolean := p_estimate < 0;
BEGIN
    status := 'active';
    reserved_amount := 0;
    p_estimate := round(p_estimate, 6);

    IF p_subject_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_operation, 255)
       OR (p_estimate IS NOT NULL AND NOT bursar.is_credit_numeric(p_estimate))
       OR v_negative_estimate
       OR NOT bursar.is_nonempty_bounded_text(p_idempotency_key, 255)
       OR (
           p_feature IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_feature, 255)
       )
       OR p_ttl IS NULL
       OR NOT pg_catalog.isfinite(p_ttl)
       OR p_ttl <= interval '0'
       OR NOT bursar.is_bounded_json_object(
           COALESCE(p_metadata, '{}'::jsonb),
           16384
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
        error_code := 'invalid_request';
        RETURN NEXT;
        RETURN;
    END IF;

    IF p_expected_revision_no IS NOT NULL THEN
        PERFORM pg_advisory_xact_lock_shared(hashtextextended(
            'bursar.tenant:' || bursar.require_tenant_id()::text || ':catalog.active', 0
        ));
    END IF;
    v_account := bursar.account_for_subject(p_subject_id);
    v_at := clock_timestamp();
    v_expires_at := bursar.lease_deadline(v_at, p_ttl);
    IF v_expires_at IS NULL THEN
        error_code := 'invalid_request';
        RETURN NEXT;
        RETURN;
    END IF;

    SELECT *
    INTO v_existing
    FROM bursar.credit_leases
    WHERE account_id = v_account
      AND idempotency_key = p_idempotency_key
    FOR UPDATE;

    IF FOUND THEN
        IF v_existing.operation IS DISTINCT FROM p_operation OR v_existing.feature IS DISTINCT FROM p_feature THEN
            error_code := 'idempotency_conflict';
            RETURN NEXT;
            RETURN;
        ELSIF v_existing.status = 'settled' OR (v_existing.status = 'active' AND v_existing.expires_at > v_at) THEN
            IF v_existing.status = 'active' THEN
                UPDATE bursar.credit_leases AS lease
                SET expires_at = greatest(lease.expires_at, v_expires_at)
                WHERE lease.id = v_existing.id
                RETURNING * INTO v_existing;
            END IF;
            RETURN QUERY
            SELECT
                v_existing.id,
                v_existing.status,
                COALESCE(v_existing.reserved_amount, 0)::numeric,
                NULL::text,
                v_existing.expires_at,
                v_existing.minimum_balance::numeric,
                state.available,
                state.reserved
            FROM bursar.get_credit_state(p_subject_id) AS state;
            RETURN;
        ELSIF v_existing.status = 'active' THEN
            PERFORM bursar.expire_account_leases(v_account, v_at);
        END IF;
    END IF;

    -- Resolve the pinned plan and both admission limits together. The caller
    -- already owns the account lock, including on a first admission.
    SELECT
        plan AS policy,
        assignment.starts_at,
        -COALESCE(plan.credit_line, 0) AS minimum_balance
    INTO v_policy
    FROM bursar.account_plan_assignments AS assignment
    JOIN bursar.catalog_plans AS plan
      ON plan.id = assignment.plan_id AND plan.catalog_revision_id = assignment.catalog_revision_id
    WHERE assignment.account_id = v_account
      AND assignment.starts_at <= v_at
    FOR SHARE OF assignment;
    v_plan := v_policy.policy;
    v_plan_id := v_plan.id;
    v_revision := COALESCE(v_plan.catalog_revision_id, (
        SELECT revision.id FROM bursar.catalog_revisions AS revision WHERE revision.status = 'active'
    ));

    IF p_expected_revision_no IS NOT NULL AND (
        v_plan_id IS DISTINCT FROM p_expected_plan_id OR NOT EXISTS (
            SELECT 1 FROM bursar.catalog_revisions AS revision
            WHERE revision.id = v_revision AND revision.revision_no = p_expected_revision_no
        )
    ) THEN
        RAISE EXCEPTION 'stale_quote' USING ERRCODE = 'PZ003';
    END IF;

    v_minimum_balance := COALESCE(v_policy.minimum_balance, 0);
    v_max_concurrent := COALESCE(
        (v_plan.definition #>> ARRAY['concurrency', 'operations', p_operation])::integer,
        (v_plan.definition #>> '{concurrency,max_in_flight}')::integer
    );

    IF v_revision IS NULL THEN
        error_code := 'missing_active_catalog';
        RETURN NEXT;
        RETURN;
    END IF;

    SELECT admission.window_id, admission.covered, admission.error_code, admission.remaining
    INTO STRICT v_allowance_window_id, v_allowance_reserved, error_code, v_allowance_remaining
    FROM bursar.admit_operation(
        v_account, v_plan, v_policy.starts_at, p_operation, p_feature,
        COALESCE(p_measures, '{}'::jsonb), p_idempotency_key, p_estimate, v_at, true
    ) AS admission;
    IF error_code IS NOT NULL THEN
        RETURN NEXT;
        RETURN;
    END IF;

    SELECT balance INTO v_balance FROM bursar.credit_accounts WHERE id = v_account;
    SELECT COALESCE(sum(granted - consumed), 0)
    INTO v_expired
    FROM bursar.credit_lots
    WHERE account_id = v_account
      AND consumed < granted
      AND credit_lots.expires_at <= v_at;

    -- Operation-specific pools do not consume shared capacity.
    SELECT
        COALESCE(sum(lease.reserved_amount - lease.reserved_allowance), 0),
        count(*) FILTER (WHERE CASE
            WHEN v_plan.definition #> ARRAY['concurrency', 'operations', p_operation] IS NOT NULL
                THEN lease.operation = p_operation
            ELSE NOT COALESCE(v_plan.definition #> '{concurrency,operations}', '{}'::jsonb) ? lease.operation
        END)
    INTO v_reserved, v_active_count
    FROM bursar.credit_leases AS lease
    WHERE lease.account_id = v_account
      AND lease.status = 'active'
      AND lease.expires_at > v_at;

    v_credit_estimate := COALESCE(p_estimate, 0) - v_allowance_reserved;

    IF (p_estimate IS NULL AND greatest(v_balance - v_expired - v_reserved - v_minimum_balance, 0)
            + v_allowance_remaining <= 0)
       OR (v_credit_estimate > 0 AND v_balance - v_expired - v_reserved - v_credit_estimate < v_minimum_balance) THEN
        error_code := 'insufficient_credits';
        RETURN NEXT;
        RETURN;
    END IF;

    IF v_max_concurrent IS NOT NULL AND v_active_count >= v_max_concurrent
    THEN
        error_code := 'concurrency_limit';
        RETURN NEXT;
        RETURN;
    END IF;

    IF v_allowance_window_id IS NOT NULL
       AND v_allowance_reserved > 0
    THEN
        UPDATE bursar.allowance_windows
        SET reserved = reserved + v_allowance_reserved
        WHERE id = v_allowance_window_id;
    END IF;

    INSERT INTO bursar.credit_leases(
        account_id,
        operation,
        feature,
        measures,
        dimensions,
        metadata,
        catalog_revision_id,
        plan_id,
        plan_anchor_at,
        reserved_amount,
        reserved_allowance,
        allowance_window_id,
        minimum_balance,
        created_at,
        updated_at,
        expires_at,
        idempotency_key
    )
    VALUES (
        v_account,
        p_operation,
        p_feature,
        COALESCE(p_measures, '{}'::jsonb),
        COALESCE(p_dimensions, '{}'::jsonb),
        COALESCE(p_metadata, '{}'::jsonb),
        v_revision,
        v_plan_id,
        v_policy.starts_at,
        p_estimate,
        v_allowance_reserved,
        v_allowance_window_id,
        v_minimum_balance,
        v_at,
        v_at,
        v_expires_at,
        p_idempotency_key
    )
    ON CONFLICT (tenant_id, account_id, idempotency_key) DO UPDATE
    SET operation = EXCLUDED.operation, feature = EXCLUDED.feature,
        measures = EXCLUDED.measures, dimensions = EXCLUDED.dimensions, metadata = EXCLUDED.metadata,
        catalog_revision_id = EXCLUDED.catalog_revision_id, plan_id = EXCLUDED.plan_id,
        plan_anchor_at = EXCLUDED.plan_anchor_at, reserved_amount = EXCLUDED.reserved_amount,
        reserved_allowance = EXCLUDED.reserved_allowance, allowance_window_id = EXCLUDED.allowance_window_id,
        minimum_balance = EXCLUDED.minimum_balance, created_at = EXCLUDED.created_at,
        updated_at = EXCLUDED.updated_at, expires_at = EXCLUDED.expires_at, status = 'active'
    RETURNING * INTO v_lease;

    IF v_plan_id IS NOT NULL THEN
        PERFORM bursar.reserve_operation_quotas(
            v_lease, v_plan.plan_key, v_policy.starts_at
        );
    END IF;

    RETURN QUERY
    SELECT
        v_lease.id,
        'active'::bursar.lease_status,
        COALESCE(p_estimate, 0),
        NULL::text,
        v_expires_at,
        v_minimum_balance,
        v_balance - v_expired - v_reserved - v_credit_estimate,
        v_reserved + v_credit_estimate;
END
$$;

-- Each trial rolls back its writes, including account creation and blocked events.
CREATE FUNCTION bursar.preview_operations(
    p_subject_id uuid,
    p_requests jsonb,
    p_expected_plan_id uuid,
    p_expected_revision_no bigint
)
RETURNS TABLE (request_index integer, error_code text, spendable numeric)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_request jsonb;
    v_account uuid;
    v_estimate numeric;
    v_available numeric;
    v_line numeric;
    v_allowance numeric;
    v_result record;
BEGIN
    IF p_subject_id IS NULL OR jsonb_typeof(p_requests) IS DISTINCT FROM 'array'
       OR jsonb_array_length(p_requests) NOT BETWEEN 1 AND 100 THEN
        RAISE EXCEPTION 'invalid preview requests' USING ERRCODE = '22023';
    END IF;
    IF p_expected_revision_no IS NOT NULL THEN
        PERFORM pg_advisory_xact_lock_shared(hashtextextended(
            'bursar.tenant:' || bursar.require_tenant_id()::text || ':catalog.active', 0
        ));
    END IF;
    FOR v_request, request_index IN
        SELECT value, (ordinality - 1)::integer FROM jsonb_array_elements(p_requests) WITH ORDINALITY
    LOOP
        error_code := NULL;
        spendable := 0;
        BEGIN
            v_account := bursar.account_for_subject(p_subject_id);
            SELECT COALESCE(state.available, 0) INTO v_available FROM bursar.get_credit_state(p_subject_id) AS state;
            SELECT COALESCE(plan.credit_line, 0) INTO v_line
            FROM bursar.account_plan_assignments AS assignment
            JOIN bursar.catalog_plans AS plan ON plan.id = assignment.plan_id
            WHERE assignment.account_id = v_account AND assignment.starts_at <= now();
            SELECT allowance_remaining INTO v_allowance FROM bursar.get_subject_allowance(p_subject_id);
            spendable := greatest(COALESCE(v_available, 0) + COALESCE(v_line, 0), 0) + COALESCE(v_allowance, 0);
            BEGIN
                v_estimate := (v_request->>'estimate')::numeric;
            EXCEPTION WHEN invalid_text_representation OR numeric_value_out_of_range THEN
                error_code := 'invalid_request';
            END;
            IF error_code IS NULL THEN
                SELECT * INTO v_result FROM bursar.create_lease_for_operation(
                    p_subject_id, v_request->>'operation', v_estimate, bursar.uuid_v7()::text,
                    p_feature => v_request->>'feature', p_measures => COALESCE(v_request->'measures', '{}'::jsonb),
                    p_expected_plan_id => p_expected_plan_id, p_expected_revision_no => p_expected_revision_no
                );
                error_code := v_result.error_code;
            END IF;
            RAISE EXCEPTION 'preview rollback' USING ERRCODE = 'PZ099';
        EXCEPTION WHEN SQLSTATE 'PZ099' THEN
            NULL;
        END;
        RETURN NEXT;
    END LOOP;
END
$$;

-- Migration: 017_operation_lease_rpc.sql
-- Purpose: Expose the plan-aware operation lease entry point.
-- Depends on: 014_lease_capacity_rpc.sql and 015_policy_window_rpc.sql.
-- Security: Tenant-scoped admission locks the account before capacity checks.
--   Callers provide quote expectations. The database resolves the policy.

-- Lock the tenant account before replay, policy, headroom, allowance, quota, and
-- concurrency checks. Canonical numeric request digests fence idempotency; the
-- created lease snapshots policy and atomically reserves allowance, credit, and
-- quota capacity so identical retries return the durable lease outcome.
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
    p_minimum_balance numeric DEFAULT null,
    p_max_concurrent integer DEFAULT null,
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
    v_digest bytea;
    v_balance numeric;
    v_expired numeric;
    v_reserved numeric;
    v_credit_estimate numeric;
    v_allowance_reserved numeric := 0;
    v_allowance_window_id uuid;
    v_revision uuid;
    v_plan_id uuid;
    v_lease bursar.credit_leases;
    v_max_concurrent integer;
    v_global_max_concurrent integer;
    v_active_count bigint;
    v_operation_count bigint;
    v_at timestamptz;
    v_expires_at timestamptz;
    v_negative_estimate boolean := p_estimate < 0;
    v_deferred boolean := false;
    v_deferred_count bigint;
    v_allowance_available numeric := 0;
    v_window_start timestamptz;
    v_window_end timestamptz;
BEGIN
    status := 'active';
    reserved_amount := 0;
    p_estimate := round(p_estimate, 6);
    p_minimum_balance := round(p_minimum_balance, 6);

    IF p_subject_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_operation, 255)
       OR p_estimate IS NULL
       OR NOT bursar.is_credit_numeric(p_estimate)
       OR v_negative_estimate
       OR NOT bursar.is_nonempty_bounded_text(p_idempotency_key, 255)
       OR (
           p_feature IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_feature, 255)
       )
       OR p_ttl IS NULL
       OR NOT pg_catalog.isfinite(p_ttl)
       OR p_ttl <= interval '0'
       OR (p_max_concurrent IS NOT NULL AND p_max_concurrent < 1)
       OR (
           p_minimum_balance IS NOT NULL
           AND NOT bursar.is_credit_numeric(p_minimum_balance)
       )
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

    -- Idempotency describes only caller input. Derived plan policy is persisted
    -- on the lease, but must not turn a retry into a conflict after activation
    -- or assignment changes.
    v_digest := pg_catalog.sha256(
        convert_to(
            jsonb_build_object(
                'operation', p_operation,
                'estimate', bursar.digest_numeric_text(p_estimate),
                'minimum_balance',
                    bursar.digest_numeric_text(p_minimum_balance),
                'max_concurrent', p_max_concurrent,
                'ttl', p_ttl::text,
                'feature', p_feature,
                'measures', COALESCE(p_measures, '{}'::jsonb),
                'dimensions', COALESCE(p_dimensions, '{}'::jsonb),
                'metadata', COALESCE(p_metadata, '{}'::jsonb)
            )::text,
            'UTF8'
        )
    );

    SELECT *
    INTO v_existing
    FROM bursar.credit_leases
    WHERE account_id = v_account
      AND idempotency_key = p_idempotency_key;

    IF FOUND THEN
        IF v_existing.request_digest <> v_digest THEN
            error_code := 'idempotency_conflict';
            RETURN NEXT;
        ELSE
            IF v_existing.status = 'active'
               AND v_existing.expires_at <= v_at
            THEN
                PERFORM bursar.finish_unused_lease(v_existing.id, 'expired');
                v_existing.status := 'expired';
            END IF;

            RETURN QUERY
            SELECT
                v_existing.id,
                v_existing.status,
                v_existing.reserved_amount::numeric,
                NULL::text,
                v_existing.expires_at,
                v_existing.minimum_balance::numeric,
                state.available,
                state.reserved
            FROM bursar.get_credit_state(p_subject_id) AS state;
        END IF;
        RETURN;
    END IF;

    -- Resolve the pinned plan and both admission limits together. The caller
    -- already owns the account lock, including on a first admission.
    SELECT
        plan AS policy,
        assignment.starts_at,
        CASE WHEN credit.policy_type = 'credit_line' THEN -credit.credit_limit ELSE 0 END AS minimum_balance,
        COALESCE(
            (admission.definition->'operations'->p_operation->'max_in_flight')::integer,
            admission.max_in_flight
        ) AS max_concurrent,
        admission.max_in_flight AS global_max_concurrent,
        admission.definition->'deferred_settlement'->>p_operation AS deferred_feature
    INTO v_policy
    FROM bursar.account_plan_assignments AS assignment
    JOIN bursar.catalog_plans AS plan
      ON plan.id = assignment.plan_id AND plan.catalog_revision_id = assignment.catalog_revision_id
    LEFT JOIN bursar.catalog_credit_policies AS credit
      ON credit.catalog_revision_id = plan.catalog_revision_id AND credit.policy_key = plan.credit_policy_key
    LEFT JOIN bursar.catalog_admission_policies AS admission
      ON admission.catalog_revision_id = plan.catalog_revision_id AND admission.policy_key = plan.admission_policy_key
    WHERE assignment.account_id = v_account
      AND assignment.starts_at <= v_at AND (assignment.ends_at IS NULL OR assignment.ends_at > v_at)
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

    v_deferred := p_estimate = 0 AND p_feature IS NOT NULL
        AND p_feature IS NOT DISTINCT FROM v_policy.deferred_feature
        AND EXISTS (
            SELECT 1 FROM bursar.catalog_entitlement_features AS feature
            LEFT JOIN bursar.catalog_plan_features AS override
              ON override.catalog_revision_id = feature.catalog_revision_id
             AND override.plan_key = v_plan.plan_key
             AND override.feature_key = feature.feature_key
            WHERE feature.catalog_revision_id = v_plan.catalog_revision_id
              AND feature.feature_key = p_feature
              AND COALESCE(override.feature_value, feature.default_value) = 'true'::jsonb
        );

    IF v_plan_id IS NOT NULL THEN
        IF (p_minimum_balance IS NOT NULL AND p_minimum_balance <> v_policy.minimum_balance)
           OR (p_max_concurrent IS NOT NULL AND p_max_concurrent IS DISTINCT FROM v_policy.max_concurrent)
        THEN
            error_code := 'policy_mismatch';
            RETURN NEXT;
            RETURN;
        END IF;
        p_minimum_balance := v_policy.minimum_balance;
        v_max_concurrent := v_policy.max_concurrent;
        v_global_max_concurrent := v_policy.global_max_concurrent;
    ELSE
        p_minimum_balance := COALESCE(p_minimum_balance, 0);
        v_max_concurrent := p_max_concurrent;
    END IF;

    IF v_revision IS NULL THEN
        error_code := 'missing_active_catalog';
        RETURN NEXT;
        RETURN;
    END IF;

    SELECT admission.window_id, admission.covered, admission.error_code
    INTO STRICT v_allowance_window_id, v_allowance_reserved, error_code
    FROM bursar.admit_operation(
        v_account, v_plan, v_policy.starts_at, p_operation, p_feature,
        COALESCE(p_measures, '{}'::jsonb), p_idempotency_key, p_estimate, v_at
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

    -- Check headroom and both concurrency limits against the same active leases.
    SELECT
        COALESCE(sum(lease.reserved_amount - lease.reserved_allowance), 0),
        count(*),
        count(*) FILTER (WHERE lease.operation = p_operation),
        count(*) FILTER (WHERE lease.deferred_settlement)
    INTO v_reserved, v_active_count, v_operation_count, v_deferred_count
    FROM bursar.credit_leases AS lease
    WHERE lease.account_id = v_account
      AND lease.status = 'active'
      AND lease.expires_at > v_at;

    v_credit_estimate := p_estimate - v_allowance_reserved;

    -- Deferred calls never compete with a monetary lease. This protects
    -- already admitted fixed-cost work if a caller adds such leases later.
    IF (v_deferred AND v_reserved > 0)
       OR (NOT v_deferred AND v_credit_estimate > 0 AND v_deferred_count > 0)
    THEN
        error_code := 'max_concurrent_reached';
        RETURN NEXT;
        RETURN;
    END IF;

    IF v_deferred THEN
        -- admit_operation checks entitlement, operation, quotas and creates the
        -- allowance window even though the estimate itself is zero. Admission
        -- is based on net credit and unused allowance, under the account lock.
        IF v_plan.credit_allowance_amount IS NOT NULL THEN
            IF v_plan.credit_allowance_reset_anchor = 'rolling' THEN
                SELECT window_start, window_end INTO v_window_start, v_window_end
                FROM bursar.policy_period_window(
                    v_policy.starts_at, v_plan.credit_allowance_reset_unit,
                    v_plan.credit_allowance_reset_count, v_plan.credit_allowance_reset_anchor,
                    v_plan.credit_allowance_reset_timezone, v_at
                );
                v_allowance_available := bursar.rolling_allowance_remaining(
                    v_account, v_plan.id, v_plan.catalog_revision_id,
                    v_plan.credit_allowance_amount, v_window_start, v_window_end
                );
            ELSIF v_allowance_window_id IS NOT NULL THEN
                SELECT greatest(allowance - reserved - consumed, 0)
                INTO v_allowance_available FROM bursar.allowance_windows
                WHERE id = v_allowance_window_id;
            END IF;
        END IF;
        IF v_balance - v_expired - v_reserved + v_allowance_available <= 0 THEN
            error_code := 'insufficient_headroom';
            RETURN NEXT;
            RETURN;
        END IF;
    ELSIF v_balance - v_expired - v_reserved - v_credit_estimate < p_minimum_balance THEN
        error_code := 'insufficient_headroom';
        RETURN NEXT;
        RETURN;
    END IF;

    IF (v_global_max_concurrent IS NOT NULL AND v_active_count >= v_global_max_concurrent)
       OR (v_max_concurrent IS NOT NULL AND v_operation_count >= v_max_concurrent)
    THEN
        error_code := 'max_concurrent_reached';
        RETURN NEXT;
        RETURN;
    END IF;

    IF v_allowance_window_id IS NOT NULL
       AND v_allowance_reserved > 0
    THEN
        UPDATE bursar.allowance_windows
        SET reserved = reserved + v_allowance_reserved
        WHERE id = v_allowance_window_id
          AND reserved + consumed + v_allowance_reserved <= allowance;

        IF NOT FOUND THEN
            error_code := 'allowance_race';
            RETURN NEXT;
            RETURN;
        END IF;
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
        reserved_amount,
        reserved_allowance,
        allowance_window_id,
        minimum_balance,
        deferred_settlement,
        max_concurrent,
        created_at,
        updated_at,
        expires_at,
        idempotency_key,
        request_digest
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
        p_estimate,
        v_allowance_reserved,
        v_allowance_window_id,
        p_minimum_balance,
        v_deferred,
        v_max_concurrent,
        v_at,
        v_at,
        v_expires_at,
        p_idempotency_key,
        v_digest
    )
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
        p_estimate,
        NULL::text,
        v_expires_at,
        p_minimum_balance,
        v_balance - v_expired - v_reserved - v_credit_estimate,
        v_reserved + v_credit_estimate;
END
$$;

-- Migration: 012_allowance_charge_rpc.sql
-- Purpose: Share allowance calculations between charges, leases, and balance queries.
-- Depends on: Credit and catalog tables, 009_credit_account_rpc.sql, and
--   runtime quota and policy helpers in 013 and 014.
-- Security: Invoker functions use tenant RLS. Writers hold the account lock.

-- All rolling allowance readers use (start, end]. Positive-only predicates
-- match the covering indexes and exclude receipts and leases with no allowance.
-- Rolling allowances have no fixed period to prorate on a plan change.
CREATE FUNCTION bursar.rolling_allowance_remaining(
    p_account_id uuid,
    p_assignment_starts_at timestamptz,
    p_allowance numeric,
    p_window_start timestamptz,
    p_window_end timestamptz
)
RETURNS numeric
LANGUAGE sql
STABLE
SET search_path TO ''
AS $$
    SELECT greatest(p_allowance - consumed.amount - held.amount, 0)
    FROM (
        SELECT COALESCE(sum(charge.allowance_covered), 0) AS amount
        FROM bursar.credit_usage_charges AS charge
        WHERE charge.account_id = p_account_id
          AND charge.allowance_covered > 0
          AND NOT EXISTS (
              SELECT 1 FROM bursar.usage_charge_reversals AS reversal
              WHERE reversal.charge_id = charge.id AND reversal.tenant_id = charge.tenant_id
          )
          AND charge.event_at > p_window_start
          AND charge.event_at >= p_assignment_starts_at
          AND charge.event_at <= p_window_end
    ) AS consumed
    CROSS JOIN (
        SELECT COALESCE(sum(lease.reserved_allowance), 0) AS amount
        FROM bursar.credit_leases AS lease
        WHERE lease.account_id = p_account_id
          AND lease.created_at >= p_assignment_starts_at
          AND lease.created_at > p_window_start
          AND lease.created_at <= p_window_end
          AND lease.status = 'active'
          AND lease.reserved_allowance > 0
          AND lease.expires_at > p_window_end
    ) AS held
$$;

-- Charges and leases share one policy decision under the caller's account
-- lock. A planless subject can use catalog feature defaults, but has no
-- allowance or quota. Sample p_at after taking the account lock and use it
-- for the receipt or lease, expiry checks, and both policy windows.
CREATE FUNCTION bursar.admit_operation(
    p_account_id uuid,
    p_plan bursar.catalog_plans,
    p_starts_at timestamptz,
    p_operation text,
    p_feature text,
    p_measures jsonb,
    p_idempotency_key text,
    p_requested numeric,
    p_at timestamptz,
    p_unknown_quota boolean DEFAULT false
)
RETURNS TABLE (window_id uuid, covered numeric, error_code text, remaining numeric)
LANGUAGE plpgsql SET search_path TO '' AS $$
DECLARE
    v_start timestamptz;
    v_end timestamptz;
BEGIN
    covered := 0;
    remaining := 0;
    IF p_plan.id IS NOT NULL
       AND p_plan.definition->'allowed_operations' <> '"all"'::jsonb
       AND NOT p_operation = ANY(p_plan.allowed_operations)
    THEN
        error_code := 'operation_not_allowed';
        RETURN NEXT;
        RETURN;
    END IF;

    IF p_feature IS NOT NULL AND NOT EXISTS (
        SELECT 1
        FROM bursar.catalog_entitlement_features AS feature
        LEFT JOIN bursar.catalog_plan_features AS override
          ON override.catalog_revision_id = feature.catalog_revision_id
         AND override.plan_key = p_plan.plan_key
         AND override.feature_key = feature.feature_key
        WHERE feature.catalog_revision_id = COALESCE(
                  p_plan.catalog_revision_id,
                  (SELECT id FROM bursar.catalog_revisions WHERE status = 'active')
              )
          AND feature.feature_key = p_feature
          AND COALESCE(override.feature_value, feature.default_value) NOT IN ('null'::jsonb, 'false'::jsonb)
    ) THEN
        error_code := 'feature_not_entitled';
        RETURN NEXT;
        RETURN;
    END IF;

    PERFORM bursar.expire_account_leases(p_account_id, p_at);
    IF p_plan.id IS NULL THEN
        RETURN NEXT;
        RETURN;
    END IF;

    error_code := bursar.check_operation_quotas(
        p_account_id, p_plan.id, p_plan.catalog_revision_id, p_plan.plan_key,
        p_starts_at, p_operation, p_measures, p_idempotency_key, p_at, p_unknown_quota
    );
    IF error_code IS NOT NULL OR p_plan.credit_allowance_amount IS NULL THEN
        RETURN NEXT;
        RETURN;
    END IF;

    SELECT window_start, window_end INTO v_start, v_end
    FROM bursar.policy_period_window(
        p_starts_at, p_plan.credit_allowance_reset_unit, p_plan.credit_allowance_reset_count,
        p_plan.credit_allowance_reset_anchor, p_plan.credit_allowance_reset_timezone,
        p_at
    );
    IF p_plan.credit_allowance_reset_anchor = 'rolling' THEN
        covered := bursar.rolling_allowance_remaining(
            p_account_id, p_starts_at,
            p_plan.credit_allowance_amount, v_start, v_end
        );
    ELSE
        SELECT id, greatest(allowance - reserved - consumed, 0)
        INTO window_id, covered
        FROM bursar.allowance_windows
        WHERE account_id = p_account_id
          AND window_start = v_start AND window_end = v_end
        FOR UPDATE;

        IF NOT FOUND THEN
            INSERT INTO bursar.allowance_windows (
                account_id, window_start, window_end, allowance
            ) VALUES (
                p_account_id, v_start, v_end,
                p_plan.credit_allowance_amount
            )
            RETURNING id, allowance INTO window_id, covered;
        END IF;
    END IF;

    remaining := covered;
    IF p_requested IS NULL THEN
        covered := 0;
    ELSIF covered > 0 THEN
        covered := least(covered, greatest(
            p_requested - bursar.available_credit_before_priority(p_account_id, p_plan.credit_allowance_priority),
            0
        ));
    END IF;
    RETURN NEXT;
END
$$;

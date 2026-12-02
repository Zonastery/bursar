-- Migration: 017_operation_lease_rpc.sql
-- Purpose: Expose the plan-aware operation lease entry point.
-- Depends on: 014_lease_capacity_rpc.sql and 015_policy_window_rpc.sql.
-- Security: This SECURITY DEFINER wrapper has an empty search path and delegates
--   tenant binding, exact-credit checks, locking, and lease fencing to create_lease.

-- Expose the restricted plan-aware operation lease entry point.

-- Forward the public operation contract without widening the trusted mutation
-- surface. create_lease owns request-digest idempotency, account-first lock order,
-- policy and quota admission, and the stable durable lease result.

CREATE FUNCTION bursar.create_lease_for_operation(
    p_subject_id uuid,
    p_operation text,
    p_estimate numeric,
    p_idempotency_key text,
    p_ttl interval DEFAULT interval '10 minutes',
    p_metadata jsonb DEFAULT '{}'::jsonb,
    p_feature text DEFAULT NULL,
    p_measures jsonb DEFAULT '{}'::jsonb,
    p_dimensions jsonb DEFAULT '{}'::jsonb,
    p_minimum_balance numeric DEFAULT NULL,
    p_max_concurrent integer DEFAULT NULL,
    p_expected_plan_id uuid DEFAULT NULL,
    p_expected_revision_no bigint DEFAULT NULL
)
RETURNS TABLE (
    lease_id uuid,
    status bursar.lease_status,
    reserved_amount numeric,
    error_code text
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $$
    SELECT *
    FROM bursar.create_lease(
        p_subject_id,
        p_operation,
        p_estimate,
        p_idempotency_key,
        p_minimum_balance,
        p_ttl,
        '{}'::jsonb,
        p_metadata,
        p_feature,
        p_measures,
        p_dimensions,
        p_max_concurrent,
        p_expected_plan_id,
        p_expected_revision_no
    )
$$;

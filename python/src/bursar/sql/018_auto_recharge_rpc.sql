-- Migration: 018_auto_recharge_rpc.sql
-- Purpose: Define idempotent auto-recharge claim and terminal-state transitions.
-- Depends on: Auto-recharge profiles, attempts, catalog policies, and credit accounts.
-- Security: SECURITY DEFINER RPCs require tenant context; claims use the current
--   provider environment and serialize threshold/window admission.

-- Shared eligibility predicate for trusted caller region and catalog availability.
CREATE FUNCTION bursar.offer_is_available(p_availability jsonb, p_region text)
RETURNS boolean
LANGUAGE sql STABLE
SET search_path TO ''
AS $$
    SELECT NOT (
        (p_availability->>'starts_at' IS NOT NULL AND (p_availability->>'starts_at')::timestamptz > now())
        OR (p_availability->>'ends_at' IS NOT NULL AND (p_availability->>'ends_at')::timestamptz <= now())
        OR (jsonb_array_length(COALESCE(p_availability->'regions', '[]'::jsonb)) > 0
            AND (p_region IS NULL OR NOT (p_availability->'regions' ? upper(btrim(p_region)))))
    )
$$;

-- Resolve the active policy only when the saved enrollment remains eligible.
-- Callers hold the shared catalog activation lock while using the result.
CREATE FUNCTION bursar.auto_recharge_eligible_policy(
    p_profile bursar.billing_auto_recharge_profiles
)
RETURNS SETOF bursar.catalog_auto_recharge_policies
LANGUAGE sql STABLE SET search_path TO '' AS $$
    SELECT policy.*
     FROM bursar.catalog_topups AS saved
     JOIN bursar.catalog_topups AS active
       ON active.tenant_id = saved.tenant_id AND active.topup_key = saved.topup_key
      AND ROW(active.amount_minor, active.currency, active.tax_behavior,
              active.credits_per_unit, active.bucket_key, active.min_quantity,
              active.max_quantity, active.expiry_policy, active.extends_previous)
          IS NOT DISTINCT FROM
          ROW(saved.amount_minor, saved.currency, saved.tax_behavior,
              saved.credits_per_unit, saved.bucket_key, saved.min_quantity,
              saved.max_quantity, saved.expiry_policy, saved.extends_previous)
     JOIN bursar.catalog_revisions AS revision
       ON revision.id = active.catalog_revision_id
      AND revision.tenant_id = active.tenant_id AND revision.status = 'active'
     JOIN bursar.catalog_auto_recharge_policies AS policy
       ON policy.catalog_revision_id = revision.id
      AND policy.tenant_id = revision.tenant_id
      AND active.topup_key = ANY(policy.eligible_topup_keys)
      AND (p_profile).quantity BETWEEN policy.quantity_min AND policy.quantity_max
      AND (p_profile).threshold BETWEEN policy.balance_min AND policy.balance_max
     JOIN bursar.catalog_provider_refs AS saved_ref
       ON saved_ref.catalog_revision_id = saved.catalog_revision_id
      AND saved_ref.tenant_id = saved.tenant_id
      AND saved_ref.object_type = 'topup' AND saved_ref.object_key = saved.topup_key
      AND saved_ref.provider = (p_profile).provider
      AND saved_ref.provider_environment = (p_profile).provider_environment
     JOIN bursar.catalog_provider_refs AS active_ref
       ON active_ref.catalog_revision_id = active.catalog_revision_id
      AND active_ref.tenant_id = active.tenant_id
      AND active_ref.object_type = 'topup' AND active_ref.object_key = active.topup_key
      AND active_ref.provider = saved_ref.provider
      AND active_ref.provider_environment = saved_ref.provider_environment
      AND active_ref.lookup_type = saved_ref.lookup_type
      AND active_ref.lookup_value = saved_ref.lookup_value
     WHERE saved.tenant_id = (p_profile).tenant_id
       AND saved.id = (p_profile).topup_id
       AND saved.catalog_revision_id = (p_profile).catalog_revision_id
       AND bursar.offer_is_available(active.availability, NULL);
$$;

-- Unknown outcomes need 24 hours, while bank debits can take seven days.
CREATE FUNCTION bursar.auto_recharge_attempt_is_open(
    p_state bursar.recharge_attempt_status, p_created_at timestamptz
)
RETURNS boolean LANGUAGE sql STABLE SET search_path TO '' AS $$
    SELECT CASE
        WHEN p_state IN ('claimed', 'unknown') THEN p_created_at > now() - interval '24 hours'
        WHEN p_state IN ('processing', 'action_required') THEN p_created_at > now() - interval '7 days'
        ELSE false
    END
$$;

-- Calculate the operational window and usage once for both admission and status.
CREATE FUNCTION bursar.auto_recharge_policy_window(
    p_subject_id uuid, p_period_unit text, p_period_count integer,
    p_period_anchor text, p_period_timezone text
)
RETURNS TABLE (window_start timestamptz, window_end timestamptz, attempt_count integer)
LANGUAGE sql STABLE SET search_path TO '' AS $$
    SELECT period.window_start, period.window_end, (
        SELECT count(*)::integer FROM bursar.billing_auto_recharge_attempts AS attempt
        WHERE attempt.subject_id = p_subject_id
          AND attempt.created_at >= period.window_start AND attempt.created_at < period.window_end
          AND attempt.provider_environment = bursar.current_provider_environment()
          AND (attempt.state = 'succeeded' OR bursar.auto_recharge_attempt_is_open(attempt.state, attempt.created_at))
    )
    FROM bursar.policy_period_window(NULL, p_period_unit, p_period_count,
        p_period_anchor, p_period_timezone) AS period
$$;

CREATE FUNCTION bursar.auto_recharge_decision(p_subject_id uuid)
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_profile bursar.billing_auto_recharge_profiles;
    v_policy bursar.catalog_auto_recharge_policies;
    v_spendable numeric;
    v_window record;
BEGIN
    SELECT * INTO v_profile FROM bursar.billing_auto_recharge_profiles
    WHERE subject_id = p_subject_id AND provider_environment = bursar.current_provider_environment();
    IF NOT FOUND OR NOT v_profile.enabled THEN RETURN 'disabled'; END IF;
    IF v_profile.state = 'paused' THEN RETURN 'paused'; END IF;
    SELECT * INTO v_policy FROM bursar.auto_recharge_eligible_policy(v_profile);
    IF NOT FOUND THEN RETURN 'terms_changed'; END IF;
    IF EXISTS (
        SELECT 1 FROM bursar.billing_auto_recharge_attempts AS attempt
        WHERE attempt.subject_id = p_subject_id AND attempt.provider_environment = v_profile.provider_environment
          AND bursar.auto_recharge_attempt_is_open(attempt.state, attempt.created_at)
    ) THEN RETURN 'already_processing'; END IF;
    SELECT COALESCE((SELECT available FROM bursar.get_credit_state(p_subject_id)), 0)
         + COALESCE((SELECT allowance_remaining FROM bursar.get_subject_allowance(p_subject_id)), 0)
    INTO v_spendable;
    IF v_spendable >= v_profile.threshold THEN RETURN 'above_threshold'; END IF;
    IF v_profile.last_attempt_at + make_interval(secs => v_policy.cooldown_seconds) > now()
    THEN RETURN 'cooling_down'; END IF;
    SELECT * INTO v_window FROM bursar.auto_recharge_policy_window(
        p_subject_id, v_policy.period_unit, v_policy.period_count, v_policy.period_anchor, v_policy.period_timezone
    );
    IF v_window.attempt_count >= v_policy.max_purchases THEN RETURN 'limit_reached'; END IF;
    RETURN 'due';
END $$;

-- The caller holds the subject, account, profile and attempt locks.
CREATE FUNCTION bursar.fail_auto_recharge_attempt(
    p_attempt bursar.billing_auto_recharge_attempts,
    p_provider_attempt_id text, p_failure_code text, p_failure_message text
)
RETURNS void LANGUAGE plpgsql SET search_path TO '' AS $$
DECLARE v_max_failures integer;
BEGIN
    SELECT COALESCE(active.max_consecutive_failures, saved.max_consecutive_failures)
    INTO v_max_failures
    FROM bursar.billing_auto_recharge_profiles AS profile
    LEFT JOIN LATERAL bursar.auto_recharge_eligible_policy(profile) AS active ON true
    LEFT JOIN bursar.catalog_auto_recharge_policies AS saved
      ON saved.tenant_id = profile.tenant_id AND saved.catalog_revision_id = profile.catalog_revision_id
    WHERE profile.subject_id = (p_attempt).subject_id
      AND profile.provider_environment = (p_attempt).provider_environment;
    UPDATE bursar.billing_auto_recharge_attempts
    SET state = 'failed', provider_attempt_id = COALESCE(p_provider_attempt_id, provider_attempt_id),
        failure_code = COALESCE(p_failure_code, failure_code),
        failure_message = COALESCE(p_failure_message, failure_message)
    WHERE id = (p_attempt).id AND tenant_id = (p_attempt).tenant_id;
    UPDATE bursar.billing_auto_recharge_profiles
    SET consecutive_failures = consecutive_failures + 1,
        state = CASE WHEN consecutive_failures + 1 >= v_max_failures THEN 'paused' ELSE state END,
        paused_reason = CASE WHEN consecutive_failures + 1 >= v_max_failures THEN 'payment_failed' ELSE paused_reason END
    WHERE subject_id = (p_attempt).subject_id AND provider_environment = (p_attempt).provider_environment AND enabled;
END $$;

-- The account lock serializes the spendable snapshot with deductions and holds.
CREATE FUNCTION bursar.claim_auto_recharge_attempt(p_subject_id uuid)
RETURNS TABLE (
    id uuid, subject_id uuid, provider text, provider_product_id text,
    quantity integer, quoted_amount_minor bigint, currency text, tax_behavior text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_profile bursar.billing_auto_recharge_profiles;
    v_attempt bursar.billing_auto_recharge_attempts;
    v_old bursar.billing_auto_recharge_attempts;
    v_product text;
    v_amount bigint;
    v_currency text;
    v_tax_behavior text;
    v_environment text := bursar.current_provider_environment();
BEGIN
    IF p_subject_id IS NULL THEN RETURN; END IF;
    PERFORM pg_advisory_xact_lock_shared(hashtextextended(
        'bursar.tenant:' || bursar.require_tenant_id()::text || ':catalog.active', 0
    ));
    PERFORM bursar.lock_subject(p_subject_id);
    PERFORM bursar.account_for_subject(p_subject_id);
    SELECT * INTO v_profile FROM bursar.billing_auto_recharge_profiles AS profile
    WHERE profile.subject_id = p_subject_id AND profile.provider_environment = v_environment FOR UPDATE;
    IF NOT FOUND THEN RETURN; END IF;
    FOR v_old IN
        SELECT attempt.* FROM bursar.billing_auto_recharge_attempts AS attempt
        WHERE attempt.subject_id = p_subject_id AND attempt.provider_environment = v_environment
          AND attempt.state IN ('claimed', 'unknown', 'processing', 'action_required')
          AND NOT bursar.auto_recharge_attempt_is_open(attempt.state, attempt.created_at)
        FOR UPDATE
    LOOP
        PERFORM bursar.fail_auto_recharge_attempt(v_old, NULL,
            CASE WHEN v_old.state IN ('claimed', 'unknown') THEN 'outcome_unknown' ELSE 'payment_not_completed' END,
            NULL);
    END LOOP;
    IF bursar.auto_recharge_decision(p_subject_id) <> 'due' THEN RETURN; END IF;
    SELECT ref.lookup_value, topup.amount_minor * v_profile.quantity, topup.currency, topup.tax_behavior
    INTO v_product, v_amount, v_currency, v_tax_behavior
    FROM bursar.catalog_topups AS topup
    JOIN bursar.catalog_provider_refs AS ref ON ref.tenant_id = topup.tenant_id
      AND ref.catalog_revision_id = topup.catalog_revision_id AND ref.object_type = 'topup'
      AND ref.object_key = topup.topup_key AND ref.provider = v_profile.provider
      AND ref.provider_environment = v_environment
    WHERE topup.id = v_profile.topup_id AND topup.tenant_id = v_profile.tenant_id;
    INSERT INTO bursar.billing_auto_recharge_attempts(
        subject_id, provider, provider_environment, topup_id, catalog_revision_id,
        quantity, quoted_amount_minor, currency
    ) VALUES (
        p_subject_id, v_profile.provider, v_environment, v_profile.topup_id,
        v_profile.catalog_revision_id, v_profile.quantity, v_amount, v_currency
    ) RETURNING * INTO v_attempt;
    UPDATE bursar.billing_auto_recharge_profiles AS profile SET last_attempt_at = now()
    WHERE profile.subject_id = p_subject_id AND profile.provider_environment = v_environment;
    RETURN QUERY SELECT v_attempt.id, v_attempt.subject_id, v_attempt.provider, v_product,
        v_attempt.quantity, v_attempt.quoted_amount_minor, v_attempt.currency, v_tax_behavior;
END $$;

-- Subject ownership and the posted grant, not the provider ID, identify the outcome.
CREATE FUNCTION bursar.advance_auto_recharge_attempt(
    p_subject_id uuid,
    p_attempt_id uuid,
    p_state bursar.recharge_attempt_status,
    p_provider_attempt_id text DEFAULT NULL,
    p_failure_code text DEFAULT NULL,
    p_failure_message text DEFAULT NULL
)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_attempt bursar.billing_auto_recharge_attempts;
    v_environment text := bursar.current_provider_environment();
BEGIN
    IF p_subject_id IS NULL OR p_attempt_id IS NULL OR p_state IS NULL
       OR (p_provider_attempt_id IS NOT NULL AND NOT bursar.is_nonempty_bounded_text(p_provider_attempt_id, 255))
       OR (p_failure_code IS NOT NULL AND NOT bursar.is_nonempty_bounded_text(p_failure_code, 255))
       OR (p_failure_message IS NOT NULL AND NOT bursar.is_nonempty_bounded_text(p_failure_message, 8192))
    THEN
        RAISE EXCEPTION 'invalid auto-recharge attempt update' USING ERRCODE = '22023';
    END IF;
    PERFORM bursar.lock_subject(p_subject_id, false);
    PERFORM 1 FROM bursar.credit_accounts WHERE subject_id = p_subject_id FOR UPDATE;
    PERFORM 1 FROM bursar.billing_auto_recharge_profiles
    WHERE subject_id = p_subject_id AND provider_environment = v_environment FOR UPDATE;
    SELECT * INTO v_attempt
    FROM bursar.billing_auto_recharge_attempts
    WHERE id = p_attempt_id AND subject_id = p_subject_id AND provider_environment = v_environment
    FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;

    IF p_state = 'succeeded' THEN
        IF NOT EXISTS (
            SELECT 1 FROM bursar.billing_payments AS payment
            JOIN bursar.billing_credit_grants AS grant_row
              ON grant_row.tenant_id = payment.tenant_id AND grant_row.payment_id = payment.id
            WHERE payment.provider_environment = v_environment
              AND payment.provider_payment_id = COALESCE(p_provider_attempt_id, v_attempt.provider_attempt_id)
              AND payment.subject_id = p_subject_id AND payment.tenant_id = bursar.require_tenant_id()
        ) THEN
            RAISE EXCEPTION 'auto-recharge success requires a posted payment grant' USING ERRCODE = '23514';
        END IF;
        UPDATE bursar.billing_auto_recharge_attempts
        SET state = 'succeeded', provider_attempt_id = COALESCE(p_provider_attempt_id, provider_attempt_id)
        WHERE id = p_attempt_id;
        IF v_attempt.state <> 'succeeded' THEN
            UPDATE bursar.billing_auto_recharge_profiles
            SET consecutive_failures = 0, state = 'active', paused_reason = NULL
            WHERE subject_id = p_subject_id AND provider_environment = v_environment AND enabled
              AND NOT EXISTS (
                  SELECT 1 FROM bursar.billing_auto_recharge_attempts AS other
                  WHERE other.subject_id = p_subject_id AND other.provider_environment = v_environment
                    AND other.id <> p_attempt_id
                    AND bursar.auto_recharge_attempt_is_open(other.state, other.created_at)
              );
        END IF;
        RETURN true;
    END IF;

    IF NOT bursar.auto_recharge_attempt_is_open(v_attempt.state, v_attempt.created_at) THEN
        RETURN true;
    END IF;
    IF bursar.is_subject_pseudonymized(p_subject_id) THEN p_failure_message := NULL; END IF;
    IF p_state = 'failed' THEN
        PERFORM bursar.fail_auto_recharge_attempt(v_attempt, p_provider_attempt_id, p_failure_code, p_failure_message);
    ELSE
        UPDATE bursar.billing_auto_recharge_attempts
        SET state = p_state, provider_attempt_id = COALESCE(p_provider_attempt_id, provider_attempt_id),
            failure_code = COALESCE(p_failure_code, failure_code),
            failure_message = COALESCE(p_failure_message, failure_message)
        WHERE id = p_attempt_id;
    END IF;
    IF p_state = 'action_required' THEN
        UPDATE bursar.billing_auto_recharge_profiles
        SET state = 'paused', paused_reason = 'action_required'
        WHERE subject_id = p_subject_id AND provider_environment = v_environment AND enabled;
    END IF;
    RETURN true;
END $$;

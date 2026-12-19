-- Migration: 025_plan_migration_rpc.sql
-- Purpose: Define current plan assignment, catalog rollout, and subscription transitions.
-- Depends on: Catalog plans, account assignments, allowance/quota state, and subscriptions.
-- Security: SECURITY DEFINER state machines require tenant context and serialize
--   account transitions; each RPC defines its own pin, compatibility, and replay rules.
--
-- Contents
--   1. Direct assignment and revision pinning
--   2. Catalog rollout scheduling and application
--   3. Explicit account-plan migrations
--   4. Provider subscription transitions

-- ---------------------------------------------------------------------------
-- 1. Direct assignment and revision pinning
-- ---------------------------------------------------------------------------

-- Signup and manual assignment use the defaults. Billing supplies the source
-- subscription so ownership and the plan change are committed in one write.
CREATE FUNCTION bursar.assign_plan(
    p_subject_id uuid,
    p_plan_id uuid,
    p_starts_at timestamptz DEFAULT NULL,
    p_ends_at timestamptz DEFAULT NULL,
    p_subscription_id uuid DEFAULT NULL,
    p_reason text DEFAULT 'manual_assignment'
)
RETURNS boolean
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_account uuid;
    v_plan bursar.catalog_plans;
    v_current bursar.account_plan_assignments;
    v_starts_at timestamptz := COALESCE(p_starts_at, now());
    v_source_type text := CASE WHEN p_subscription_id IS NULL THEN 'manual' ELSE 'subscription' END;
BEGIN
    IF p_subject_id IS NULL
       OR p_plan_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_reason, 255)
       OR pg_catalog.isfinite(v_starts_at) IS NOT TRUE
       OR (p_ends_at IS NOT NULL AND (
           pg_catalog.isfinite(p_ends_at) IS NOT TRUE OR p_ends_at <= v_starts_at
       ))
    THEN
        RETURN false;
    END IF;

    SELECT *
    INTO v_plan
    FROM bursar.catalog_plans
    WHERE id = p_plan_id;

    IF NOT FOUND THEN
        RETURN false;
    END IF;

    v_account := bursar.account_for_subject(p_subject_id);

    SELECT *
    INTO v_current
    FROM bursar.account_plan_assignments
    WHERE account_id = v_account
    FOR UPDATE;

    -- A continuous same-plan subscription keeps its assignment anchor across
    -- renewals and provider switches. Explicit manual intervals remain editable.
    IF v_current.plan_key = v_plan.plan_key AND v_starts_at <= now() THEN
        IF p_starts_at IS NULL AND p_ends_at IS NULL THEN
            p_ends_at := v_current.ends_at;
        END IF;
        v_starts_at := CASE
            WHEN p_subscription_id IS NOT NULL
                 AND v_current.source_type = 'subscription'
                 AND (v_current.ends_at IS NULL OR v_current.ends_at > now())
            THEN v_current.starts_at
            ELSE COALESCE(p_starts_at, v_current.starts_at)
        END;
        PERFORM set_config('bursar.assignment_reason', p_reason, true);

        UPDATE bursar.account_plan_assignments
        SET source_type = v_source_type,
            source_id = p_subscription_id,
            starts_at = v_starts_at,
            ends_at = p_ends_at
        WHERE account_id = v_account
          AND ROW(source_type, source_id, starts_at, ends_at) IS DISTINCT FROM
              ROW(v_source_type, p_subscription_id, v_starts_at, p_ends_at);
        RETURN true;
    END IF;

    IF v_current.account_id IS NOT NULL AND v_starts_at > now() THEN
        -- A future request for the exact current plan is a no-op.
        IF v_current.plan_id = p_plan_id THEN
            RETURN true;
        END IF;

        INSERT INTO bursar.plan_assignment_changes(
            account_id,
            from_plan_id,
            to_plan_id,
            change_kind,
            effective_at,
            reason
        )
        VALUES (
            v_account,
            v_current.plan_id,
            p_plan_id,
            'manual',
            p_starts_at,
            p_reason
        )
        ON CONFLICT (account_id, change_kind) WHERE state = 'scheduled' DO UPDATE
        SET from_plan_id = EXCLUDED.from_plan_id,
            to_plan_id = EXCLUDED.to_plan_id,
            effective_at = EXCLUDED.effective_at,
            reason = EXCLUDED.reason,
            error_message = NULL;

        RETURN true;
    END IF;

    PERFORM set_config('bursar.assignment_reason', p_reason, true);

    INSERT INTO bursar.account_plan_assignments(
        account_id,
        plan_id,
        catalog_revision_id,
        plan_key,
        catalog_revision_pinned,
        source_type,
        source_id,
        starts_at,
        ends_at
    )
    VALUES (
        v_account,
        p_plan_id,
        v_plan.catalog_revision_id,
        v_plan.plan_key,
        false,
        v_source_type,
        p_subscription_id,
        v_starts_at,
        p_ends_at
    )
    ON CONFLICT (tenant_id, account_id) DO UPDATE
    SET plan_id = EXCLUDED.plan_id,
        catalog_revision_id = EXCLUDED.catalog_revision_id,
        plan_key = EXCLUDED.plan_key,
        catalog_revision_pinned = false,
        source_type = EXCLUDED.source_type,
        source_id = EXCLUDED.source_id,
        starts_at = EXCLUDED.starts_at,
        ends_at = EXCLUDED.ends_at;

    RETURN true;
END
$$;

-- Public, key-based assignment boundary used by the SDK. Resolution and
-- mutation happen in one database statement, avoiding a catalog activation
-- race between a client-side lookup and assign_plan.
-- Return the resolved immutable plan identity and resulting assignment state.
CREATE FUNCTION bursar.set_subject_plan(
    p_subject_id uuid,
    p_plan_key text,
    p_starts_at timestamptz DEFAULT NULL
)
RETURNS TABLE (
    user_id uuid,
    plan_id uuid,
    plan_key text,
    plan_assigned_at timestamptz,
    assignment_state text
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_plan bursar.catalog_plans;
    v_assignment bursar.account_plan_assignments;
BEGIN
    IF p_subject_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_plan_key, 255)
       OR (
           NOT pg_catalog.isfinite(p_starts_at)
       )
    THEN
        RAISE EXCEPTION 'subject id and plan key are required'
            USING ERRCODE = '22023';
    END IF;

    SELECT plan.*
    INTO v_plan
    FROM bursar.catalog_plans AS plan
    JOIN bursar.catalog_revisions AS revision
      ON revision.id = plan.catalog_revision_id
     AND revision.status = 'active'
    WHERE plan.plan_key = p_plan_key;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown active plan key: %', p_plan_key
            USING ERRCODE = '22023';
    END IF;

    IF NOT bursar.assign_plan(p_subject_id, v_plan.id, p_starts_at) THEN
        RAISE EXCEPTION 'plan assignment was rejected'
            USING ERRCODE = 'P0001';
    END IF;

    SELECT assignment.*
    INTO v_assignment
    FROM bursar.account_plan_assignments AS assignment
    JOIN bursar.credit_accounts AS account
      ON account.id = assignment.account_id
    WHERE account.subject_id = p_subject_id
      AND account.account_kind = 'personal';

    IF NOT FOUND THEN
        RAISE EXCEPTION 'plan assignment committed without a current assignment'
            USING ERRCODE = 'P0001';
    END IF;

    -- A first assignment can itself start in the future. An existing
    -- assignment instead keeps its interval until the queued change is due.
    IF p_starts_at > now() AND (
        (v_assignment.plan_id = v_plan.id AND v_assignment.starts_at = p_starts_at)
        OR EXISTS (
            SELECT 1 FROM bursar.plan_assignment_changes AS change
            WHERE change.account_id = v_assignment.account_id
              AND change.change_kind = 'manual' AND change.state = 'scheduled'
              AND change.to_plan_id = v_plan.id AND change.effective_at = p_starts_at
        )
    ) THEN
        RETURN QUERY SELECT p_subject_id, v_plan.id, v_plan.plan_key, p_starts_at, 'scheduled'::text;
        RETURN;
    END IF;

    RETURN QUERY SELECT
        p_subject_id,
        v_assignment.plan_id,
        v_assignment.plan_key,
        v_assignment.starts_at,
        'applied'::text;
END
$$;

-- End the subject's active plan assignment with an audited reason and effective time.
CREATE FUNCTION bursar.unassign_plan(
    p_subject_id uuid,
    p_reason text DEFAULT 'manual_unassignment'
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_account uuid;
BEGIN
    IF p_subject_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_reason, 255)
    THEN
        RETURN false;
    END IF;

    -- Unassignment must never provision an account: account creation can run
    -- account_created grant programs and is not a revocation side effect.
    SELECT account.id
    INTO v_account
    FROM bursar.credit_accounts AS account
    WHERE account.subject_id = p_subject_id
      AND account.account_kind = 'personal'
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN true;
    END IF;

    PERFORM set_config('bursar.assignment_reason', p_reason, true);

    DELETE FROM bursar.account_plan_assignments
    WHERE account_id = v_account;

    RETURN true;
END
$$;

-- Both callers already locked subject, existing account and subscription in
-- that order. Never provision a missing account or revoke a manual assignment.
CREATE FUNCTION bursar.replace_subscription_entitlement_if_source(
    p_subject_id uuid,
    p_account_id uuid,
    p_subscription_id uuid,
    p_reason text
)
RETURNS boolean
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_terminal_plan_key text;
BEGIN
    IF p_account_id IS NULL THEN
        RETURN false;
    END IF;

    PERFORM set_config('bursar.assignment_reason', p_reason, true);
    DELETE FROM bursar.account_plan_assignments
    WHERE account_id = p_account_id
      AND source_type = 'subscription'
      AND source_id = p_subscription_id;

    IF NOT FOUND THEN
        RETURN false;
    END IF;

    -- The active catalog controls the terminal entitlement.
    SELECT NULLIF(revision.source_document #>> '{catalog,subscription_end_plan}', '')
    INTO v_terminal_plan_key
    FROM bursar.catalog_revisions revision
    WHERE revision.tenant_id = bursar.require_tenant_id() AND revision.status = 'active';

    IF NULLIF(btrim(v_terminal_plan_key), '') IS NOT NULL THEN
        PERFORM 1
        FROM bursar.set_subject_plan(
            p_subject_id,
            btrim(v_terminal_plan_key),
            NULL
        );

        IF NOT FOUND THEN
            RAISE EXCEPTION 'terminal plan assignment returned no result'
                USING ERRCODE = 'P0001';
        END IF;
    END IF;

    RETURN true;
END
$$;

-- Reconcile the entitlement effect of one exact persisted provider update.
-- The expected status and provider timestamp fence a caller that lost a race
-- to a newer webhook; provider environment and tenant authority come only
-- from transaction-local database context. The lock order matches provider
-- subscription upserts: subject -> personal account -> subscription.
CREATE FUNCTION bursar.reconcile_subscription_entitlement(
    p_subject_id uuid,
    p_subscription_id uuid,
    p_billing_event_id uuid,
    p_expected_status bursar.billing_subscription_status,
    p_expected_provider_updated_at timestamptz,
    p_plan_assigned_at timestamptz,
    p_apply_entitlement boolean,
    p_reason text
)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_tenant_id uuid := bursar.require_tenant_id();
    v_environment text := bursar.current_provider_environment();
    v_subscription bursar.billing_subscriptions;
    v_account_id uuid;
    v_plan_id uuid;
    v_plan_key text;
    v_replaced boolean;
    v_selected_at timestamptz;
BEGIN
    IF p_subject_id IS NULL
       OR p_subscription_id IS NULL
       OR p_billing_event_id IS NULL
       OR p_expected_status IS NULL
       OR p_apply_entitlement IS NULL
       OR pg_catalog.isfinite(p_expected_provider_updated_at) IS NOT TRUE
       OR (
           NOT pg_catalog.isfinite(p_plan_assigned_at)
       )
       OR NOT bursar.is_nonempty_bounded_text(p_reason, 255)
    THEN
        RAISE EXCEPTION 'invalid subscription entitlement reconciliation'
            USING ERRCODE = '22023';
    END IF;

    PERFORM 1
    FROM bursar.billing_events AS event
    WHERE event.tenant_id = v_tenant_id
      AND event.id = p_billing_event_id
      AND event.provider_environment = v_environment
      AND (
          event.subject_id IS NULL
          OR event.subject_id = p_subject_id
      );

    IF NOT FOUND THEN
        RAISE EXCEPTION 'billing event does not belong to reconciliation context'
            USING ERRCODE = '22023';
    END IF;

    PERFORM 1
    FROM bursar.subjects AS subject
    WHERE subject.tenant_id = v_tenant_id
      AND subject.id = p_subject_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN 'stale';
    END IF;

    -- Read the exact version while holding the subject lock. Any competing
    -- upsert for this subject must wait, so this decides whether provisioning
    -- an absent personal account is an eligible side effect.
    SELECT subscription.*
    INTO v_subscription
    FROM bursar.billing_subscriptions AS subscription
    WHERE subscription.tenant_id = v_tenant_id
      AND subscription.id = p_subscription_id
      AND subscription.subject_id = p_subject_id
      AND subscription.provider_environment = v_environment
      AND subscription.status = p_expected_status
      AND (
          subscription.provider_updated_at IS NOT DISTINCT FROM
              p_expected_provider_updated_at
          OR (
              subscription.provider_updated_at > p_expected_provider_updated_at
              AND p_expected_status = 'active'
              AND bursar.is_settled_subscription_receipt(
                  p_subscription_id, p_billing_event_id
              )
          )
      );

    IF NOT FOUND THEN
        RETURN 'stale';
    END IF;

    -- A late settled receipt retains the newer failure timestamp as its
    -- watermark; reconcile against the version actually persisted above.
    p_expected_provider_updated_at := v_subscription.provider_updated_at;

    IF p_apply_entitlement
       AND p_expected_status IN ('active', 'trialing')
    THEN
        v_account_id := bursar.account_for_subject(p_subject_id);
    ELSE
        -- Revocation and preservation never provision an account because
        -- account creation can execute account-created grant programs.
        SELECT account.id
        INTO v_account_id
        FROM bursar.credit_accounts AS account
        WHERE account.tenant_id = v_tenant_id
          AND account.subject_id = p_subject_id
          AND account.account_kind = 'personal'
        FOR UPDATE;
    END IF;

    SELECT subscription.*
    INTO v_subscription
    FROM bursar.billing_subscriptions AS subscription
    WHERE subscription.tenant_id = v_tenant_id
      AND subscription.id = p_subscription_id
      AND subscription.subject_id = p_subject_id
      AND subscription.provider_environment = v_environment
      AND subscription.status = p_expected_status
      AND subscription.provider_updated_at IS NOT DISTINCT FROM
          p_expected_provider_updated_at
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN 'stale';
    END IF;

    PERFORM 1
    FROM bursar.billing_events AS event
    WHERE event.tenant_id = v_tenant_id
      AND event.id = p_billing_event_id
      AND event.provider = v_subscription.provider
      AND event.provider_environment = v_environment
      AND (
          event.subject_id IS NULL
          OR event.subject_id = p_subject_id
      );

    IF NOT FOUND THEN
        RAISE EXCEPTION 'billing event provider does not match subscription'
            USING ERRCODE = '22023';
    END IF;

    IF v_subscription.entitlement_provider_updated_at IS NOT NULL
       AND v_subscription.entitlement_provider_updated_at =
           p_expected_provider_updated_at
    THEN
        IF v_subscription.entitlement_billing_event_id = p_billing_event_id THEN
            RETURN v_subscription.entitlement_reconciliation_outcome;
        END IF;
        IF p_expected_status <> 'active'
           OR NOT bursar.is_settled_subscription_receipt(
               p_subscription_id, p_billing_event_id
           )
        THEN
            RETURN 'stale';
        END IF;
    END IF;

    IF v_subscription.entitlement_provider_updated_at IS NOT NULL
       AND v_subscription.entitlement_provider_updated_at >
           p_expected_provider_updated_at
    THEN
        RETURN 'stale';
    END IF;

    -- A deselected subscription cannot reclaim access while another is selected.
    IF NOT p_apply_entitlement OR (
        p_expected_status IN ('active', 'trialing')
        AND v_subscription.entitlement_deselected_at IS NOT NULL
        AND EXISTS (
            SELECT 1 FROM bursar.billing_subscriptions AS selected
            WHERE selected.tenant_id = v_tenant_id
              AND selected.subject_id = p_subject_id
              AND selected.provider_environment = v_environment
              AND selected.id <> p_subscription_id
              AND selected.entitlement_selected_at IS NOT NULL
              AND selected.entitlement_deselected_at IS NULL
        )
    ) THEN
        UPDATE bursar.billing_subscriptions
        SET entitlement_provider_updated_at = p_expected_provider_updated_at,
            entitlement_billing_event_id = p_billing_event_id,
            entitlement_reconciliation_outcome = 'preserved'
        WHERE id = p_subscription_id;

        RETURN 'preserved';
    END IF;

    IF p_expected_status IN ('active', 'trialing') THEN
        SELECT plan.id, plan.plan_key
        INTO v_plan_id, v_plan_key
        FROM bursar.catalog_offers AS offer
        JOIN bursar.catalog_plans AS plan
          ON plan.catalog_revision_id = offer.catalog_revision_id
         AND plan.plan_key = offer.plan_key
        WHERE offer.id = v_subscription.offer_id
          AND offer.catalog_revision_id =
              v_subscription.catalog_revision_id;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'subscription offer has no matching plan'
                USING ERRCODE = 'P0001';
        END IF;

        IF NOT bursar.assign_plan(
            p_subject_id,
            v_plan_id,
            CASE
                WHEN p_plan_assigned_at IS NULL THEN NULL
                ELSE LEAST(p_plan_assigned_at, now())
            END,
            NULL,
            p_subscription_id,
            p_reason
        )
        THEN
            RAISE EXCEPTION 'subscription plan assignment was rejected'
                USING ERRCODE = 'P0001';
        END IF;

        PERFORM 1
        FROM bursar.account_plan_assignments AS assignment
        WHERE assignment.account_id = v_account_id
          AND assignment.plan_key = v_plan_key
          AND assignment.source_type = 'subscription'
          AND assignment.source_id = p_subscription_id;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'subscription plan source was not committed'
                USING ERRCODE = 'P0001';
        END IF;

        -- The subject lock serializes switches, including across providers.
        -- Use one timestamp after locking so concurrent transactions cannot
        -- close the previous selection before it began.
        v_selected_at := clock_timestamp();
        UPDATE bursar.billing_subscriptions
        SET entitlement_deselected_at = v_selected_at
        WHERE tenant_id = v_tenant_id
          AND subject_id = p_subject_id
          AND provider_environment = v_environment
          AND entitlement_selected_at IS NOT NULL
          AND entitlement_deselected_at IS NULL
          AND id <> p_subscription_id;

        UPDATE bursar.billing_subscriptions
        SET entitlement_selected_at = v_selected_at,
            entitlement_deselected_at = NULL,
            entitlement_provider_updated_at = p_expected_provider_updated_at,
            entitlement_billing_event_id = p_billing_event_id,
            entitlement_reconciliation_outcome = 'applied'
        WHERE id = p_subscription_id;

        RETURN 'applied';
    END IF;

    IF p_expected_status IN (
        'incomplete_expired',
        'paused',
        'canceled',
        'unpaid',
        'expired'
    )
    THEN
        v_replaced := bursar.replace_subscription_entitlement_if_source(
            p_subject_id,
            v_account_id,
            p_subscription_id,
            p_reason
        );

        UPDATE bursar.billing_subscriptions
        SET entitlement_deselected_at = CASE
                WHEN entitlement_selected_at IS NOT NULL
                    THEN COALESCE(entitlement_deselected_at, clock_timestamp())
            END,
            entitlement_provider_updated_at = p_expected_provider_updated_at,
            entitlement_billing_event_id = p_billing_event_id,
            entitlement_reconciliation_outcome = CASE
                WHEN v_replaced THEN 'revoked'
                ELSE 'preserved'
            END
        WHERE id = p_subscription_id;

        RETURN CASE WHEN v_replaced THEN 'revoked' ELSE 'preserved' END;
    END IF;

    -- past_due retains access through grace, while incomplete has not earned
    -- positive entitlement. Neither state may replace a manual assignment.
    UPDATE bursar.billing_subscriptions
    SET entitlement_provider_updated_at = p_expected_provider_updated_at,
        entitlement_billing_event_id = p_billing_event_id,
        entitlement_reconciliation_outcome = 'preserved'
    WHERE id = p_subscription_id;

    RETURN 'preserved';
END
$$;

-- Atomically mark one still-current grace deadline and replace only the plan
-- assignment owned by that exact subscription. The subject check prevents a
-- caller from combining another subject with a tenant-visible subscription.
-- A true result means the grace marker committed; source mismatch or a missing
-- account intentionally does not turn a successfully marked expiry into false.
CREATE FUNCTION bursar.expire_subscription_grace_period(
    p_subject_id uuid,
    p_subscription_id uuid,
    p_expected_grace_ends_at timestamptz,
    p_expired_at timestamptz
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_account_id uuid;
BEGIN
    IF p_subject_id IS NULL OR p_subscription_id IS NULL THEN
        RETURN false;
    END IF;

    -- Match subscription upserts' subject -> account -> subscription order so
    -- webhook persistence and grace maintenance cannot deadlock each other.
    PERFORM 1
    FROM bursar.subjects AS subject
    WHERE subject.id = p_subject_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN false;
    END IF;

    SELECT account.id INTO v_account_id
    FROM bursar.credit_accounts AS account
    WHERE account.subject_id = p_subject_id
      AND account.account_kind = 'personal'
    FOR UPDATE;

    -- Compare and mark the exact deadline under the subscription row lock.
    UPDATE bursar.billing_subscriptions AS subscription
    SET grace_expired_at = p_expired_at,
        entitlement_deselected_at = CASE
            WHEN entitlement_selected_at IS NOT NULL
                THEN COALESCE(entitlement_deselected_at, clock_timestamp())
        END
    WHERE subscription.id = p_subscription_id
      AND subscription.subject_id = p_subject_id
      AND pg_catalog.isfinite(p_expected_grace_ends_at) IS TRUE
      AND pg_catalog.isfinite(p_expired_at) IS TRUE
      AND status = 'past_due'
      AND grace_ends_at = p_expected_grace_ends_at
      AND grace_ends_at <= p_expired_at
      AND grace_expired_at IS NULL;

    IF NOT FOUND THEN
        RETURN false;
    END IF;

    PERFORM bursar.replace_subscription_entitlement_if_source(
        p_subject_id,
        v_account_id,
        p_subscription_id,
        'subscription_grace_expired'
    );

    RETURN true;
END
$$;

-- Pin or unpin a subject so automatic catalog rollouts respect explicit revision choice.
CREATE FUNCTION bursar.set_plan_revision_pin(
    p_subject_id uuid,
    p_pinned boolean
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_account_id uuid;
BEGIN
    IF p_subject_id IS NULL OR p_pinned IS NULL THEN
        RETURN false;
    END IF;

    UPDATE bursar.account_plan_assignments AS assignment
    SET catalog_revision_pinned = p_pinned
    FROM bursar.credit_accounts AS account
    WHERE account.subject_id = p_subject_id
      AND account.account_kind = 'personal'
      AND assignment.account_id = account.id
    RETURNING assignment.account_id INTO v_account_id;

    IF NOT FOUND THEN
        RETURN false;
    END IF;

    IF p_pinned THEN
        UPDATE bursar.plan_assignment_changes
        SET state = 'canceled',
            error_message = NULL
        WHERE account_id = v_account_id
          AND change_kind = 'catalog_revision'
          AND state = 'scheduled';
    END IF;

    RETURN true;
END
$$;

-- Transfer compatible allowance and quota state between revisions of the same
-- logical plan, optionally rejecting incompatible policy changes.
CREATE FUNCTION bursar.carry_catalog_plan_revision_state(
    p_account_id uuid,
    p_from_plan_id uuid,
    p_to_plan_id uuid,
    p_require_compatible boolean DEFAULT TRUE
)
RETURNS void
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_from bursar.catalog_plans;
    v_to bursar.catalog_plans;
    v_allowance_compatible boolean;
BEGIN
    IF p_require_compatible IS NULL THEN
        RAISE EXCEPTION 'compatibility requirement must be explicit'
            USING ERRCODE = '22023';
    END IF;

    SELECT * INTO v_from
    FROM bursar.catalog_plans
    WHERE id = p_from_plan_id;

    SELECT * INTO v_to
    FROM bursar.catalog_plans
    WHERE id = p_to_plan_id;

    IF v_from.id IS NULL
       OR v_to.id IS NULL
       OR v_from.plan_key <> v_to.plan_key
    THEN
        RAISE EXCEPTION 'catalog revision state requires one stable plan key'
            USING ERRCODE = '22023';
    END IF;

    v_allowance_compatible := ROW(
        v_from.credit_allowance_reset_unit,
        v_from.credit_allowance_reset_count,
        v_from.credit_allowance_reset_anchor,
        v_from.credit_allowance_reset_timezone
    ) IS NOT DISTINCT FROM ROW(
        v_to.credit_allowance_reset_unit,
        v_to.credit_allowance_reset_count,
        v_to.credit_allowance_reset_anchor,
        v_to.credit_allowance_reset_timezone
    );

    IF p_require_compatible
       AND v_from.credit_allowance_amount IS NOT NULL
       AND v_to.credit_allowance_amount IS NOT NULL
       AND NOT v_allowance_compatible
    THEN
        RAISE EXCEPTION
            'immediate rollout cannot change the active allowance window for plan %; use next_renewal or new_assignments_only',
            v_to.plan_key
            USING ERRCODE = '22023';
    END IF;

    IF p_require_compatible
       AND EXISTS (
           SELECT 1
           FROM bursar.catalog_plan_quotas AS source_quota
           JOIN bursar.catalog_plan_quotas AS target_quota
             ON target_quota.catalog_revision_id =
                    v_to.catalog_revision_id
            AND target_quota.plan_key = v_to.plan_key
            AND target_quota.quota_key = source_quota.quota_key
           WHERE source_quota.catalog_revision_id =
                    v_from.catalog_revision_id
             AND source_quota.plan_key = v_from.plan_key
             AND ROW(
                    source_quota.operation_key,
                    source_quota.measure_key,
                    source_quota.window_policy
                 ) IS DISTINCT FROM ROW(
                    target_quota.operation_key,
                    target_quota.measure_key,
                    target_quota.window_policy
                 )
       )
    THEN
        RAISE EXCEPTION
            'immediate rollout cannot change an active quota identity or window for plan %; use next_renewal or new_assignments_only',
            v_to.plan_key
            USING ERRCODE = '22023';
    END IF;

    IF v_from.credit_allowance_amount IS NOT NULL
       AND v_to.credit_allowance_amount IS NOT NULL
       AND v_allowance_compatible
    THEN
        UPDATE bursar.allowance_windows AS allowance
        SET plan_id = v_to.id,
            catalog_revision_id = v_to.catalog_revision_id,
            allowance = v_to.credit_allowance_amount
        WHERE allowance.account_id = p_account_id
          AND allowance.plan_id = v_from.id
          AND allowance.catalog_revision_id = v_from.catalog_revision_id
          AND allowance.window_end > now();
    END IF;

    UPDATE bursar.quota_windows AS quota_window
    SET plan_id = v_to.id,
        catalog_revision_id = v_to.catalog_revision_id,
        operation_key = target_quota.operation_key,
        measure_key = target_quota.measure_key,
        quota_limit = target_quota.quota_limit,
        enforcement = target_quota.enforcement
    FROM bursar.catalog_plan_quotas AS source_quota
    JOIN bursar.catalog_plan_quotas AS target_quota
      ON target_quota.catalog_revision_id = v_to.catalog_revision_id
     AND target_quota.plan_key = v_to.plan_key
     AND target_quota.quota_key = source_quota.quota_key
     AND target_quota.operation_key = source_quota.operation_key
     AND target_quota.measure_key = source_quota.measure_key
     AND target_quota.window_policy = source_quota.window_policy
    WHERE source_quota.catalog_revision_id = v_from.catalog_revision_id
      AND source_quota.plan_key = v_from.plan_key
      AND quota_window.account_id = p_account_id
      AND quota_window.plan_id = v_from.id
      AND quota_window.catalog_revision_id = v_from.catalog_revision_id
      AND quota_window.quota_key = source_quota.quota_key
      AND quota_window.window_end > now();
END
$$;

-- ---------------------------------------------------------------------------
-- 2. Catalog rollout scheduling and application
-- ---------------------------------------------------------------------------

-- Compare only the configuration a plan actually uses. Rate-card inheritance
-- and operation pricing are included, while unrelated offers and labels do not
-- cause account transitions. The result is computed once per plan pair below.
CREATE FUNCTION bursar.effective_plan_configuration(p_plan_id uuid)
RETURNS jsonb
LANGUAGE sql STABLE SECURITY INVOKER SET search_path TO '' AS $$
    WITH RECURSIVE context AS (
        SELECT plan.*, revision.source_document AS doc
        FROM bursar.catalog_plans AS plan
        JOIN bursar.catalog_revisions AS revision ON revision.id = plan.catalog_revision_id
        WHERE plan.id = p_plan_id
    ), cards AS (
        SELECT context.rate_card AS card_key,
               context.doc #> ARRAY['pricing', 'rate_cards', context.rate_card] AS card,
               ARRAY[context.rate_card] AS visited
        FROM context WHERE context.rate_card IS NOT NULL
        UNION ALL
        SELECT cards.card->>'extends',
               context.doc #> ARRAY['pricing', 'rate_cards', cards.card->>'extends'],
               cards.visited || (cards.card->>'extends')
        FROM cards CROSS JOIN context
        WHERE cards.card->>'extends' IS NOT NULL
          AND NOT (cards.card->>'extends') = ANY(cards.visited)
    )
    SELECT jsonb_build_object(
        'plan', context.definition - 'display_name' - 'description' - 'evolution',
        'credit_policy', context.doc #> ARRAY['credits', 'policies', context.credit_policy_key],
        'admission_policy', context.doc #> ARRAY['admission', 'policies', context.admission_policy_key],
        'entitlements', context.doc->'entitlements',
        'operations', COALESCE((
            SELECT jsonb_object_agg(entry.key, entry.value)
            FROM jsonb_each(COALESCE(context.doc #> '{pricing,operations}', '{}'::jsonb)) AS entry
            WHERE context.definition->'allowed_operations' = '"all"'::jsonb
               OR entry.key = ANY(context.allowed_operations)
        ), '{}'::jsonb),
        'rate_cards', COALESCE((
            SELECT jsonb_object_agg(cards.card_key,
                (cards.card - 'operations') || jsonb_build_object('operations', COALESCE((
                    SELECT jsonb_object_agg(entry.key, entry.value)
                    FROM jsonb_each(COALESCE(cards.card->'operations', '{}'::jsonb)) AS entry
                    WHERE context.definition->'allowed_operations' = '"all"'::jsonb
                       OR entry.key = ANY(context.allowed_operations)
                ), '{}'::jsonb)))
            FROM cards
        ), '{}'::jsonb)
    ) FROM context
$$;

-- Validate a newly activated revision's rollout manifest, apply explicit pin
-- overrides, and schedule or apply each eligible plan change.
CREATE FUNCTION bursar.schedule_catalog_plan_rollout(
    p_catalog_revision_id uuid,
    p_rollout jsonb DEFAULT '{"plans": {}}'::jsonb
)
RETURNS integer
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    assignment_row record;
    override_row record;
    v_effective_at timestamptz;
    v_count integer := 0;
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM bursar.catalog_revisions
        WHERE id = p_catalog_revision_id
          AND status = 'active'
    )
    THEN
        RAISE EXCEPTION 'rollout target must be active'
            USING ERRCODE = '22023';
    END IF;

    FOR override_row IN
        SELECT entry.key AS plan_key, entry.value AS policy
        FROM jsonb_each(COALESCE(p_rollout->'plans', '{}'::jsonb))
            AS entry(key, value)
    LOOP
        IF NOT EXISTS (
               SELECT 1
               FROM bursar.catalog_plans AS plan
               WHERE plan.catalog_revision_id = p_catalog_revision_id
                 AND plan.plan_key = override_row.plan_key
           )
        THEN
            RAISE EXCEPTION 'invalid rollout policy for plan %',
                override_row.plan_key
                USING ERRCODE = '22023';
        END IF;

        IF override_row.policy->>'effective' = 'next_renewal'
           AND NOT EXISTS (
               SELECT 1
               FROM bursar.catalog_offers AS offer
               WHERE offer.catalog_revision_id = p_catalog_revision_id
                 AND offer.plan_key = override_row.plan_key
           )
        THEN
            RAISE EXCEPTION
                'next_renewal rollout requires a subscription offer for plan %',
                override_row.plan_key
                USING ERRCODE = '22023';
        END IF;
    END LOOP;

    IF EXISTS (
        SELECT 1
        FROM bursar.catalog_plans AS plan
        WHERE plan.catalog_revision_id = p_catalog_revision_id
          AND plan.default_rollout = 'next_renewal'
          AND NOT EXISTS (
              SELECT 1
              FROM bursar.catalog_offers AS offer
              WHERE offer.catalog_revision_id = p_catalog_revision_id
                AND offer.plan_key = plan.plan_key
          )
    )
    THEN
        RAISE EXCEPTION
            'next_renewal default rollout requires a subscription offer'
            USING ERRCODE = '22023';
    END IF;

    FOR assignment_row IN
        -- Expand pricing only for plans still referenced by an assignment.
        WITH plan_pairs AS MATERIALIZED (
            SELECT old_plan.id AS old_id, replacement.id AS new_id,
                replacement.default_rollout,
                bursar.effective_plan_configuration(old_plan.id)
                    IS NOT DISTINCT FROM
                bursar.effective_plan_configuration(replacement.id) AS unchanged
            FROM bursar.catalog_plans AS old_plan
            JOIN bursar.catalog_plans AS replacement
              ON replacement.catalog_revision_id = p_catalog_revision_id
             AND replacement.plan_key = old_plan.plan_key
            WHERE old_plan.catalog_revision_id <> p_catalog_revision_id
              AND EXISTS (
                  SELECT 1 FROM bursar.account_plan_assignments AS current_plan
                  WHERE current_plan.plan_id = old_plan.id
              )
        )
        SELECT
            assignment.account_id,
            assignment.plan_id AS from_plan_id,
            assignment.ends_at AS assignment_ends_at,
            assignment.source_type,
            assignment.source_id,
            assignment.catalog_revision_pinned,
            plan_pairs.new_id AS to_plan_id,
            plan_pairs.unchanged,
            COALESCE(
                p_rollout #>> ARRAY['plans', assignment.plan_key, 'effective'],
                plan_pairs.default_rollout
            ) AS rollout_strategy,
            COALESCE(
                (p_rollout #>> ARRAY['plans', assignment.plan_key, 'include_pinned'])::boolean,
                false
            ) AS include_pinned
        FROM bursar.account_plan_assignments AS assignment
        JOIN plan_pairs ON plan_pairs.old_id = assignment.plan_id
        WHERE assignment.catalog_revision_id <> p_catalog_revision_id
          AND (NOT plan_pairs.unchanged OR EXISTS (
              SELECT 1 FROM bursar.plan_assignment_changes AS pending
              WHERE pending.account_id = assignment.account_id
                AND pending.change_kind = 'catalog_revision'
                AND pending.state = 'scheduled'
          ))
        ORDER BY assignment.account_id
        FOR UPDATE OF assignment
    LOOP
        IF assignment_row.catalog_revision_pinned
           AND NOT assignment_row.include_pinned
        THEN
            CONTINUE;
        END IF;

        IF assignment_row.unchanged OR assignment_row.rollout_strategy = 'new_assignments_only' THEN
            UPDATE bursar.plan_assignment_changes
            SET state = 'canceled', error_message = NULL
            WHERE account_id = assignment_row.account_id
              AND change_kind = 'catalog_revision' AND state = 'scheduled';
            CONTINUE;
        END IF;

        IF assignment_row.rollout_strategy = 'immediate' THEN
            PERFORM bursar.carry_catalog_plan_revision_state(
                assignment_row.account_id,
                assignment_row.from_plan_id,
                assignment_row.to_plan_id,
                true
            );

            PERFORM set_config(
                'bursar.assignment_reason',
                'catalog_revision_immediate',
                true
            );

            UPDATE bursar.account_plan_assignments
            SET plan_id = assignment_row.to_plan_id,
                catalog_revision_id = p_catalog_revision_id
            WHERE account_id = assignment_row.account_id;

            UPDATE bursar.plan_assignment_changes
            SET state = 'canceled',
                error_message = NULL
            WHERE account_id = assignment_row.account_id
              AND change_kind = 'catalog_revision'
              AND state = 'scheduled';

            UPDATE bursar.plan_assignment_changes
            SET from_plan_id = assignment_row.to_plan_id
            WHERE account_id = assignment_row.account_id
              AND change_kind = 'manual'
              AND state = 'scheduled'
              AND from_plan_id = assignment_row.from_plan_id
              AND to_plan_id <> assignment_row.to_plan_id;

            v_count := v_count + 1;
        ELSIF assignment_row.rollout_strategy = 'next_renewal' THEN
            v_effective_at := NULL;
            SELECT subscription.current_period_end
            INTO v_effective_at
            FROM bursar.billing_subscriptions AS subscription
            JOIN bursar.credit_accounts AS account
              ON account.subject_id = subscription.subject_id
             AND account.account_kind = 'personal'
            WHERE account.id = assignment_row.account_id
              AND assignment_row.source_type = 'subscription'
              AND subscription.id = assignment_row.source_id
              AND subscription.entitlement_selected_at IS NOT NULL
              AND subscription.entitlement_deselected_at IS NULL
              AND subscription.provider_environment = bursar.current_provider_environment()
              AND subscription.status IN ('trialing', 'active', 'past_due');

            v_effective_at := COALESCE(
                v_effective_at,
                assignment_row.assignment_ends_at
            );

            IF v_effective_at IS NULL THEN
                -- Open-ended manual assignments have no renewal to schedule.
                -- Keep their existing revision while other accounts progress.
                UPDATE bursar.plan_assignment_changes
                SET state = 'canceled', error_message = NULL
                WHERE account_id = assignment_row.account_id
                  AND change_kind = 'catalog_revision' AND state = 'scheduled';
                CONTINUE;
            END IF;

            INSERT INTO bursar.plan_assignment_changes(
                account_id,
                from_plan_id,
                to_plan_id,
                change_kind,
                pin_overridden,
                effective_at,
                reason
            )
            VALUES (
                assignment_row.account_id,
                assignment_row.from_plan_id,
                assignment_row.to_plan_id,
                'catalog_revision',
                assignment_row.include_pinned,
                v_effective_at,
                'catalog_revision_next_renewal'
            )
            ON CONFLICT (account_id, change_kind)
                WHERE state = 'scheduled' DO UPDATE
            SET from_plan_id = EXCLUDED.from_plan_id,
                to_plan_id = EXCLUDED.to_plan_id,
                pin_overridden = EXCLUDED.pin_overridden,
                effective_at = EXCLUDED.effective_at,
                reason = EXCLUDED.reason,
                error_message = NULL;

            v_count := v_count + 1;
        ELSE
            RAISE EXCEPTION 'invalid catalog rollout strategy'
                USING ERRCODE = '22023';
        END IF;
    END LOOP;

    RETURN v_count;
END
$$;

-- Claim and apply a bounded SKIP LOCKED batch of due plan changes, preserving
-- assignment history and compatible policy-window state.
CREATE FUNCTION bursar.apply_due_plan_assignment_changes(
    p_limit integer DEFAULT 100
)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_change_id bigint;
    change_row record;
    current_assignment bursar.account_plan_assignments;
    target_plan bursar.catalog_plans;
    v_count integer := 0;
BEGIN
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 1000 THEN
        RAISE EXCEPTION 'invalid batch size' USING ERRCODE = '22023';
    END IF;

    FOR v_change_id IN
        SELECT pending_change.id
        FROM bursar.plan_assignment_changes AS pending_change
        JOIN bursar.account_plan_assignments AS assignment
          ON assignment.account_id = pending_change.account_id
        WHERE pending_change.state = 'scheduled'
          AND pending_change.effective_at <= now()
        ORDER BY
            pending_change.effective_at,
            CASE pending_change.change_kind
                WHEN 'catalog_revision' THEN 0
                ELSE 1
            END,
            pending_change.id
        FOR UPDATE OF assignment SKIP LOCKED
        LIMIT p_limit
    LOOP
        SELECT *
        INTO change_row
        FROM bursar.plan_assignment_changes
        WHERE id = v_change_id
          AND state = 'scheduled'
          AND effective_at <= now()
        FOR UPDATE SKIP LOCKED;

        IF NOT FOUND THEN
            CONTINUE;
        END IF;

        SELECT *
        INTO target_plan
        FROM bursar.catalog_plans
        WHERE id = change_row.to_plan_id;

        SELECT *
        INTO current_assignment
        FROM bursar.account_plan_assignments
        WHERE account_id = change_row.account_id
        FOR UPDATE;

        IF target_plan.id IS NULL
           OR current_assignment.account_id IS NULL
           OR current_assignment.plan_id <> change_row.from_plan_id
           OR (
               change_row.change_kind = 'catalog_revision'
               AND current_assignment.plan_key <> target_plan.plan_key
           )
        THEN
            UPDATE bursar.plan_assignment_changes
            SET state = 'failed',
                error_message = 'current assignment changed before apply'
            WHERE id = change_row.id;
            CONTINUE;
        END IF;

        IF change_row.change_kind = 'catalog_revision' THEN
            -- A rollback or a removed plan has no replacement pair during
            -- rollout. Do not install its superseded target at renewal.
            IF NOT EXISTS (
                SELECT 1 FROM bursar.catalog_revisions
                WHERE id = target_plan.catalog_revision_id AND status = 'active'
            ) THEN
                UPDATE bursar.plan_assignment_changes
                SET state = 'canceled', error_message = NULL
                WHERE id = change_row.id;
                CONTINUE;
            END IF;

            PERFORM bursar.carry_catalog_plan_revision_state(
                change_row.account_id,
                change_row.from_plan_id,
                change_row.to_plan_id,
                false
            );
        END IF;

        PERFORM set_config(
            'bursar.assignment_reason',
            change_row.reason,
            true
        );

        IF change_row.change_kind = 'catalog_revision' THEN
            UPDATE bursar.account_plan_assignments
            SET plan_id = target_plan.id,
                catalog_revision_id = target_plan.catalog_revision_id,
                plan_key = target_plan.plan_key
            WHERE account_id = change_row.account_id
              AND plan_id = change_row.from_plan_id;
        ELSE
            UPDATE bursar.account_plan_assignments
            SET plan_id = target_plan.id,
                catalog_revision_id = target_plan.catalog_revision_id,
                plan_key = target_plan.plan_key,
                catalog_revision_pinned = false,
                source_type = 'manual',
                source_id = NULL,
                starts_at = change_row.effective_at,
                ends_at = NULL
            WHERE account_id = change_row.account_id
              AND plan_id = change_row.from_plan_id;
        END IF;

        IF FOUND THEN
            UPDATE bursar.plan_assignment_changes
            SET state = 'applied',
                applied_at = now()
            WHERE id = change_row.id;

            IF change_row.change_kind = 'catalog_revision' THEN
                UPDATE bursar.plan_assignment_changes
                SET from_plan_id = target_plan.id
                WHERE account_id = change_row.account_id
                  AND change_kind = 'manual'
                  AND state = 'scheduled'
                  AND from_plan_id = change_row.from_plan_id
                  AND to_plan_id <> target_plan.id;
            ELSE
                UPDATE bursar.plan_assignment_changes
                SET state = 'canceled',
                    error_message = NULL
                WHERE account_id = change_row.account_id
                  AND change_kind = 'catalog_revision'
                  AND state = 'scheduled';
            END IF;

            v_count := v_count + 1;
        ELSE
            UPDATE bursar.plan_assignment_changes
            SET state = 'failed',
                error_message = 'current assignment changed before apply'
            WHERE id = change_row.id;
        END IF;
    END LOOP;

    RETURN v_count;
END
$$;

-- ---------------------------------------------------------------------------
-- 3. Explicit account-plan migrations
-- ---------------------------------------------------------------------------

-- The two tenant-composite FKs and the distinct-plan check validate this request.
CREATE FUNCTION bursar.start_plan_migration(p_from_plan_id uuid, p_to_plan_id uuid)
RETURNS uuid
LANGUAGE sql
BEGIN ATOMIC
    INSERT INTO bursar.credit_plan_migrations (from_plan_id, to_plan_id)
    VALUES (p_from_plan_id, p_to_plan_id)
    RETURNING id;
END;

-- Advance one migration through a bounded account batch using its stable cursor.
CREATE FUNCTION bursar.migrate_plan_batch(
    p_migration_id uuid,
    p_batch_size integer DEFAULT 100
)
RETURNS TABLE (
    migrated integer,
    done boolean,
    next_cursor uuid
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_migration bursar.credit_plan_migrations;
    v_target bursar.catalog_plans;
    v_count integer := 0;
    assignment_row record;
BEGIN
    IF p_batch_size IS NULL OR p_batch_size < 1 OR p_batch_size > 1000 THEN
        RAISE EXCEPTION 'invalid batch size' USING ERRCODE = '22023';
    END IF;

    SELECT *
    INTO v_migration
    FROM bursar.credit_plan_migrations
    WHERE id = p_migration_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown plan migration: %', p_migration_id
            USING ERRCODE = '22023';
    END IF;

    IF v_migration.status <> 'running' THEN
        RETURN QUERY
        SELECT
            0,
            v_migration.status = 'completed',
            v_migration.cursor_account_id;
        RETURN;
    END IF;

    SELECT *
    INTO v_target
    FROM bursar.catalog_plans
    WHERE id = v_migration.to_plan_id;

    FOR assignment_row IN
        SELECT assignment.account_id
        FROM bursar.account_plan_assignments AS assignment
        -- Migrating all plans must not detach subscriptions or reset dates
        -- for accounts already on the target.
        WHERE assignment.plan_id <> v_target.id
          AND (v_migration.from_plan_id IS NULL OR assignment.plan_id = v_migration.from_plan_id)
          AND (
              v_migration.cursor_account_id IS NULL
              OR assignment.account_id > v_migration.cursor_account_id
          )
        ORDER BY assignment.account_id
        LIMIT p_batch_size
        FOR UPDATE
    LOOP
        PERFORM set_config(
            'bursar.assignment_reason',
            'manual_plan_migration',
            true
        );

        UPDATE bursar.account_plan_assignments
        SET plan_id = v_target.id,
            catalog_revision_id = v_target.catalog_revision_id,
            plan_key = v_target.plan_key,
            catalog_revision_pinned = false,
            source_type = 'migration',
            source_id = NULL,
            starts_at = now(),
            ends_at = NULL
        WHERE account_id = assignment_row.account_id;

        v_count := v_count + 1;
        v_migration.cursor_account_id := assignment_row.account_id;
    END LOOP;

    UPDATE bursar.credit_plan_migrations
    SET cursor_account_id = v_migration.cursor_account_id,
        migrated_count = migrated_count + v_count,
        status = CASE
            WHEN v_count < p_batch_size THEN 'completed'
            ELSE status
        END
    WHERE id = p_migration_id;

    RETURN QUERY
    SELECT
        v_count,
        v_count < p_batch_size,
        v_migration.cursor_account_id;
END
$$;

-- ---------------------------------------------------------------------------
-- 4. Provider subscription transitions
-- ---------------------------------------------------------------------------

-- Create or replay one transition for a subscription selected by tenant-scoped UUID,
-- fencing effective behavior and target offer with an immutable idempotency key.
CREATE FUNCTION bursar.open_subscription_change(
    p_subscription_id uuid,
    p_to_offer_id uuid,
    p_effective_at timestamptz,
    p_effective_behavior text,
    p_idempotency_key text,
    p_proration_behavior text,
    p_region text,
    p_quote_fingerprint text
)
RETURNS TABLE (
    change_record bursar.billing_subscription_changes,
    error_code text,
    created boolean
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    subscription_row bursar.billing_subscriptions;
    target_offer bursar.catalog_offers;
    change_row bursar.billing_subscription_changes;
BEGIN
    IF p_subscription_id IS NULL
       OR p_to_offer_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_idempotency_key, 255)
       OR pg_catalog.isfinite(p_effective_at) IS NOT TRUE
       OR p_effective_behavior IS NULL
       OR p_effective_behavior NOT IN ('immediate', 'renewal')
       OR (p_region IS NOT NULL AND (octet_length(p_region) > 16 OR upper(btrim(p_region)) !~ '^[A-Z]{2}(-[A-Z0-9]{1,3})?$'))
       OR (p_quote_fingerprint IS NOT NULL AND NOT bursar.is_nonempty_bounded_text(p_quote_fingerprint, 255))
       OR p_proration_behavior IS NULL
       OR p_proration_behavior NOT IN (
           'provider_default',
           'invoice_immediately',
           'none'
       )
    THEN
        RETURN QUERY SELECT NULL::bursar.billing_subscription_changes, 'invalid_request', false;
        RETURN;
    END IF;

    SELECT *
    INTO subscription_row
    FROM bursar.billing_subscriptions
    WHERE id = p_subscription_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN QUERY SELECT NULL::bursar.billing_subscription_changes, 'missing_subscription', false;
        RETURN;
    END IF;

    -- The subscription lock serializes creators. Replays only read their
    -- existing change; applying it may already hold that change's row lock.
    SELECT *
    INTO change_row
    FROM bursar.billing_subscription_changes
    WHERE subscription_id = p_subscription_id
      AND idempotency_key = p_idempotency_key;

    IF FOUND THEN
        IF change_row.to_offer_id <> p_to_offer_id
           OR change_row.region IS DISTINCT FROM upper(btrim(p_region))
           OR change_row.quote_fingerprint IS DISTINCT FROM p_quote_fingerprint
           OR (p_quote_fingerprint IS NULL AND (
               change_row.effective_at IS DISTINCT FROM p_effective_at
               OR change_row.effective_behavior <> p_effective_behavior
               OR change_row.proration_behavior <> p_proration_behavior
           ))
        THEN
            RETURN QUERY
            SELECT NULL::bursar.billing_subscription_changes, 'idempotency_conflict', false;
        ELSE
            RETURN QUERY SELECT change_row, NULL::text, false;
        END IF;
        RETURN;
    END IF;

    SELECT offer.*
    INTO target_offer
    FROM bursar.catalog_offers AS offer
    JOIN bursar.catalog_revisions AS revision
      ON revision.id = offer.catalog_revision_id
     AND revision.status = 'active'
    WHERE offer.id = p_to_offer_id;

    IF NOT FOUND OR subscription_row.offer_id = p_to_offer_id THEN
        RETURN QUERY SELECT NULL::bursar.billing_subscription_changes, 'invalid_target_offer', false;
        RETURN;
    END IF;

    IF NOT bursar.offer_is_available(target_offer.availability, p_region) THEN
        RETURN QUERY SELECT NULL::bursar.billing_subscription_changes, 'offer_unavailable', false;
        RETURN;
    END IF;

    IF EXISTS (
        SELECT 1
        FROM bursar.billing_subscription_changes
        WHERE subscription_id = p_subscription_id
          AND billing_subscription_changes.state IN ('awaiting_payment', 'scheduled')
    )
    THEN
        RETURN QUERY SELECT NULL::bursar.billing_subscription_changes, 'open_change_exists', false;
        RETURN;
    END IF;

    INSERT INTO bursar.billing_subscription_changes(
        subscription_id,
        state,
        from_offer_id,
        from_catalog_revision_id,
        to_offer_id,
        to_catalog_revision_id,
        effective_at,
        effective_behavior,
        proration_behavior,
        idempotency_key,
        region,
        quote_fingerprint,
        error_message
    )
    VALUES (
        p_subscription_id,
        CASE
            WHEN p_effective_behavior = 'renewal' THEN 'scheduled'
            ELSE 'awaiting_payment'
        END,
        subscription_row.offer_id,
        subscription_row.catalog_revision_id,
        target_offer.id,
        target_offer.catalog_revision_id,
        p_effective_at,
        p_effective_behavior,
        p_proration_behavior,
        p_idempotency_key,
        upper(btrim(p_region)),
        p_quote_fingerprint,
        CASE WHEN p_quote_fingerprint IS NOT NULL THEN 'provider_outcome_unknown' ELSE NULL END
    )
    RETURNING * INTO change_row;

    RETURN QUERY SELECT change_row, NULL::text, true;
END
$$;

-- Advance an open subscription transition through its legal provider outcome,
-- storing the latest non-null provider operation ID and bounded failure detail.
CREATE FUNCTION bursar.advance_subscription_change(
    p_change_id bigint,
    p_state text,
    p_provider_operation_id text DEFAULT NULL,
    p_error_message text DEFAULT NULL
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    change_row bursar.billing_subscription_changes;
    subscription_row bursar.billing_subscriptions;
    v_subject uuid;
    v_error_message text;
BEGIN
    IF p_change_id IS NULL
       OR p_state IS NULL
       OR p_state NOT IN (
        'awaiting_payment', 'scheduled', 'applied', 'canceled', 'failed'
    )
       OR (
           p_provider_operation_id IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(
               p_provider_operation_id,
               255
           )
       )
       OR (
           p_error_message IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_error_message, 8192)
       )
    THEN
        RETURN false;
    END IF;

    SELECT *
    INTO change_row
    FROM bursar.billing_subscription_changes
    WHERE id = p_change_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN false;
    END IF;

    SELECT subscription.subject_id
    INTO v_subject
    FROM bursar.billing_subscriptions AS subscription
    WHERE subscription.id = change_row.subscription_id;

    v_error_message := CASE
        WHEN bursar.is_subject_pseudonymized(v_subject) THEN NULL
        ELSE p_error_message
    END;

    IF p_provider_operation_id IS NOT NULL
       AND change_row.provider_operation_id IS NOT NULL
       AND change_row.provider_operation_id <> p_provider_operation_id
    THEN
        RETURN false;
    END IF;

    IF change_row.state = p_state THEN
        UPDATE bursar.billing_subscription_changes
        SET provider_operation_id = COALESCE(
                provider_operation_id,
                p_provider_operation_id
            ),
            error_message = CASE
                WHEN p_state = 'failed'
                     OR (p_state IN ('awaiting_payment', 'scheduled')
                         AND v_error_message = 'provider_outcome_unknown')
                    THEN COALESCE(v_error_message, error_message)
                WHEN p_state IN ('awaiting_payment', 'scheduled') AND v_error_message IS NULL THEN NULL
                ELSE error_message
            END
        WHERE id = p_change_id;

        RETURN true;
    END IF;

    IF (change_row.state, p_state) NOT IN (
        ('awaiting_payment', 'scheduled'),
        -- Providers such as Dodo confirm an immediate plan change with a
        -- single subscription.plan_changed event. That event is both the
        -- payment confirmation and the effective subscription transition,
        -- so it must be able to advance the persisted change directly.
        ('awaiting_payment', 'applied'),
        ('awaiting_payment', 'canceled'),
        ('awaiting_payment', 'failed'),
        ('scheduled', 'applied'),
        ('scheduled', 'canceled'),
        ('scheduled', 'failed')
    )
    THEN
        RETURN false;
    END IF;

    IF p_state = 'applied' THEN
        SELECT *
        INTO subscription_row
        FROM bursar.billing_subscriptions
        WHERE id = change_row.subscription_id
        FOR UPDATE;

        IF ROW(
            subscription_row.offer_id,
            subscription_row.catalog_revision_id
        ) IS DISTINCT FROM ROW(
            change_row.from_offer_id,
            change_row.from_catalog_revision_id
        )
           AND ROW(
               subscription_row.offer_id,
               subscription_row.catalog_revision_id
           ) IS DISTINCT FROM ROW(
               change_row.to_offer_id,
               change_row.to_catalog_revision_id
           )
        THEN
            RETURN false;
        END IF;

        UPDATE bursar.billing_subscriptions
        SET offer_id = change_row.to_offer_id,
            catalog_revision_id = change_row.to_catalog_revision_id
        WHERE id = change_row.subscription_id
          AND offer_id = change_row.from_offer_id
          AND catalog_revision_id = change_row.from_catalog_revision_id;
    END IF;

    UPDATE bursar.billing_subscription_changes
    SET state = p_state,
        provider_operation_id = COALESCE(
            p_provider_operation_id,
            provider_operation_id
        ),
        error_message = CASE
            WHEN p_state = 'failed'
                THEN COALESCE(v_error_message, error_message)
            WHEN p_state IN ('applied', 'canceled') OR (p_state IN ('awaiting_payment', 'scheduled') AND v_error_message IS NULL) THEN NULL
            WHEN p_state IN ('awaiting_payment', 'scheduled') AND v_error_message = 'provider_outcome_unknown' THEN v_error_message
            ELSE error_message
        END
    WHERE id = p_change_id;

    RETURN true;
END
$$;

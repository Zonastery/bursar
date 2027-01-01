-- Migration: 023_plan_migration_rpc.sql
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

-- Assignment changes adjust the current period without rewriting its usage.
CREATE FUNCTION bursar.adjust_assignment_allowance()
RETURNS trigger LANGUAGE plpgsql SET search_path TO '' AS $$
DECLARE
    v_old_plan bursar.catalog_plans;
    v_new_plan bursar.catalog_plans;
    v_old_start timestamptz;
    v_old_end timestamptz;
    v_new_start timestamptz;
    v_new_end timestamptz;
    v_old_at timestamptz;
    v_new_at timestamptz;
    v_prorate boolean := false;
    v_old_share numeric := 1;
    v_new_share numeric := 1;
    v_days numeric;
BEGIN
    IF TG_OP = 'UPDATE' AND ROW(OLD.plan_id, OLD.starts_at) IS NOT DISTINCT FROM
        ROW(NEW.plan_id, NEW.starts_at) THEN
        RETURN NEW;
    END IF;

    IF TG_OP <> 'INSERT' THEN
        SELECT * INTO v_old_plan FROM bursar.catalog_plans WHERE id = OLD.plan_id;
        IF v_old_plan.credit_allowance_amount IS NOT NULL
           AND v_old_plan.credit_allowance_reset_anchor <> 'rolling' THEN
            v_old_at := greatest(statement_timestamp(), OLD.starts_at);
            SELECT window_start, window_end INTO v_old_start, v_old_end
            FROM bursar.policy_period_window(
                OLD.starts_at, v_old_plan.credit_allowance_reset_unit,
                v_old_plan.credit_allowance_reset_count, v_old_plan.credit_allowance_reset_anchor,
                v_old_plan.credit_allowance_reset_timezone, v_old_at
            );
        END IF;
    END IF;
    IF TG_OP <> 'DELETE' THEN
        SELECT * INTO v_new_plan FROM bursar.catalog_plans WHERE id = NEW.plan_id;
        IF v_new_plan.credit_allowance_amount IS NOT NULL
           AND v_new_plan.credit_allowance_reset_anchor <> 'rolling' THEN
            v_new_at := greatest(statement_timestamp(), NEW.starts_at);
            SELECT window_start, window_end INTO v_new_start, v_new_end
            FROM bursar.policy_period_window(
                NEW.starts_at, v_new_plan.credit_allowance_reset_unit,
                v_new_plan.credit_allowance_reset_count, v_new_plan.credit_allowance_reset_anchor,
                v_new_plan.credit_allowance_reset_timezone, v_new_at
            );
        END IF;
    END IF;

    IF TG_OP = 'UPDATE' THEN
        v_prorate := OLD.subscription_id IS NOT NULL AND OLD.subscription_id = NEW.subscription_id
            AND OLD.plan_key <> NEW.plan_key;
    END IF;
    IF v_prorate AND v_old_start IS NOT NULL THEN
        v_days := greatest(round(extract(epoch FROM (v_old_end - v_old_start)) / 86400), 1);
        v_old_share := least(ceil(extract(epoch FROM (v_old_end - v_old_at)) / 86400), v_days) / v_days;
    END IF;
    IF v_old_start IS NOT NULL THEN
        INSERT INTO bursar.allowance_windows (account_id, window_start, window_end, allowance)
        VALUES (OLD.account_id, v_old_start, v_old_end, v_old_plan.credit_allowance_amount)
        ON CONFLICT (tenant_id, account_id, window_start, window_end) DO NOTHING;
    END IF;
    IF v_prorate AND v_new_start IS NOT NULL THEN
        v_days := greatest(round(extract(epoch FROM (v_new_end - v_new_start)) / 86400), 1);
        v_new_share := least(ceil(extract(epoch FROM (v_new_end - v_new_at)) / 86400), v_days) / v_days;
    END IF;

    -- Add first: both assignments commonly refer to the same window.
    IF v_new_start IS NOT NULL THEN
        INSERT INTO bursar.allowance_windows AS existing (account_id, window_start, window_end, allowance)
        VALUES (NEW.account_id, v_new_start, v_new_end, round(v_new_plan.credit_allowance_amount * v_new_share, 6))
        ON CONFLICT (tenant_id, account_id, window_start, window_end) DO UPDATE
        SET allowance = existing.allowance + EXCLUDED.allowance;
    END IF;
    IF v_old_start IS NOT NULL THEN
        UPDATE bursar.allowance_windows
        SET allowance = greatest(allowance - round(v_old_plan.credit_allowance_amount * v_old_share, 6), 0)
        WHERE account_id = OLD.account_id AND window_start = v_old_start AND window_end = v_old_end;
    END IF;
    RETURN COALESCE(NEW, OLD);
END
$$;

CREATE TRIGGER plan_assignment_allowance
AFTER INSERT OR DELETE OR UPDATE OF plan_id, starts_at ON bursar.account_plan_assignments
FOR EACH ROW EXECUTE FUNCTION bursar.adjust_assignment_allowance();

-- Signup and manual assignment use the defaults. Billing supplies the source
-- subscription so ownership and the plan change are committed in one write.
CREATE FUNCTION bursar.assign_plan(
    p_subject_id uuid,
    p_plan_id uuid,
    p_starts_at timestamptz DEFAULT NULL,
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
BEGIN
    IF p_subject_id IS NULL
       OR p_plan_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_reason, 255)
       OR pg_catalog.isfinite(v_starts_at) IS NOT TRUE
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

    IF p_subscription_id IS NOT NULL THEN
        IF v_current.subscription_id = p_subscription_id THEN
            v_starts_at := v_current.starts_at;
        ELSE
            SELECT history.starts_at INTO v_starts_at
            FROM bursar.account_plan_assignment_history AS history
            WHERE history.account_id = v_account AND history.subscription_id = p_subscription_id
            ORDER BY history.ends_at DESC LIMIT 1;
            v_starts_at := COALESCE(v_starts_at, p_starts_at, now());
        END IF;
    END IF;

    IF v_current.plan_key = v_plan.plan_key AND v_starts_at <= now() THEN
        IF p_subscription_id IS NULL THEN
            v_starts_at := COALESCE(p_starts_at, v_current.starts_at);
        END IF;
        PERFORM set_config('bursar.assignment_reason', p_reason, true);

        UPDATE bursar.account_plan_assignments
        SET subscription_id = p_subscription_id,
            starts_at = v_starts_at
        WHERE account_id = v_account
          AND ROW(subscription_id, starts_at) IS DISTINCT FROM
              ROW(p_subscription_id, v_starts_at);
        RETURN true;
    END IF;

    IF v_current.account_id IS NOT NULL AND v_starts_at > now() THEN
        -- A future request for the exact current plan is a no-op.
        IF v_current.plan_id = p_plan_id THEN
            RETURN true;
        END IF;

        INSERT INTO bursar.plan_assignment_changes(
            account_id,
            to_plan_key,
            change_kind,
            effective_at,
            reason
        )
        VALUES (
            v_account,
            v_plan.plan_key,
            'manual',
            p_starts_at,
            p_reason
        )
        ON CONFLICT (account_id, change_kind) WHERE state = 'scheduled' DO UPDATE
        SET to_plan_key = EXCLUDED.to_plan_key,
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
        subscription_id,
        starts_at
    )
    VALUES (
        v_account,
        p_plan_id,
        v_plan.catalog_revision_id,
        v_plan.plan_key,
        false,
        p_subscription_id,
        v_starts_at
    )
    ON CONFLICT (tenant_id, account_id) DO UPDATE
    SET plan_id = EXCLUDED.plan_id,
        catalog_revision_id = EXCLUDED.catalog_revision_id,
        plan_key = EXCLUDED.plan_key,
        catalog_revision_pinned = false,
        subscription_id = EXCLUDED.subscription_id,
        starts_at = EXCLUDED.starts_at;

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
    WHERE account.subject_id = p_subject_id;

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
              AND change.to_plan_key = v_plan.plan_key AND change.effective_at = p_starts_at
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
      AND subscription_id = p_subscription_id;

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
-- subscription upserts: subject -> account -> subscription.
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
    -- an absent account is an eligible side effect.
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

    IF v_subscription.entitlement_provider_updated_at = p_expected_provider_updated_at
       AND v_subscription.entitlement_billing_event_id = p_billing_event_id
    THEN
        RETURN v_subscription.entitlement_reconciliation_outcome;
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

        IF NOT (
            v_subscription.entitlement_selected_at IS NOT NULL
            AND v_subscription.entitlement_deselected_at IS NULL
            AND v_subscription.entitled_plan_key IS NOT DISTINCT FROM v_plan_key
            AND EXISTS (
                SELECT 1 FROM bursar.account_plan_assignments AS assignment
                WHERE assignment.account_id = v_account_id
            )
        ) THEN
          IF NOT bursar.assign_plan(
            p_subject_id,
            v_plan_id,
            CASE
                WHEN p_plan_assigned_at IS NULL THEN NULL
                ELSE LEAST(p_plan_assigned_at, now())
            END,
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
          AND assignment.subscription_id = p_subscription_id;

          IF NOT FOUND THEN
            RAISE EXCEPTION 'subscription plan source was not committed'
                USING ERRCODE = 'P0001';
          END IF;
        END IF;

        -- A paid period starts at the end of the trial, including after a lapse
        -- or a late renewal. Later reconciliations retain this anchor.
        IF p_expected_status = 'active'
           AND v_subscription.trial_end <= statement_timestamp() THEN
            UPDATE bursar.account_plan_assignments
            SET starts_at = v_subscription.trial_end
            WHERE account_id = v_account_id
              AND subscription_id = p_subscription_id
              AND starts_at < v_subscription.trial_end;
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
            entitled_plan_key = v_plan_key,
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

    SELECT account.id INTO v_account_id
    FROM bursar.credit_accounts AS account
    WHERE account.subject_id = p_subject_id
    FOR UPDATE;

    UPDATE bursar.account_plan_assignments AS assignment
    SET catalog_revision_pinned = p_pinned
    FROM bursar.credit_accounts AS account
    WHERE account.subject_id = p_subject_id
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

-- ---------------------------------------------------------------------------
-- 2. Catalog rollout scheduling and application
-- ---------------------------------------------------------------------------

-- Compare only the configuration a plan actually uses. Rate-card inheritance
-- and operation pricing are included, while unrelated offers and labels do not
-- cause account transitions. The result is computed once per plan pair below.
CREATE FUNCTION bursar.effective_plan_configuration(p_document jsonb, p_plan_key text)
RETURNS jsonb
LANGUAGE sql IMMUTABLE SECURITY INVOKER SET search_path TO '' AS $$
    WITH RECURSIVE context AS (
        SELECT p_document AS doc, p_document #> ARRAY['plans', p_plan_key] AS definition,
            COALESCE(
                p_document #>> ARRAY['plans', p_plan_key, 'rate_card'],
                CASE WHEN p_document #> '{pricing,rate_cards}' ? 'standard' THEN 'standard'
                     WHEN (SELECT count(*) FROM jsonb_object_keys(p_document #> '{pricing,rate_cards}')) = 1
                     THEN (SELECT key FROM jsonb_object_keys(p_document #> '{pricing,rate_cards}') AS key LIMIT 1)
                END
            ) AS rate_card
        WHERE p_document #> ARRAY['plans', p_plan_key] IS NOT NULL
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
        'plan', (context.definition - 'display_name' - 'description' - 'evolution' - 'rate_card')
            || jsonb_build_object('rate_card', context.rate_card),
        'entitlements', context.doc->'entitlements',
        'operations', COALESCE((
            SELECT jsonb_object_agg(entry.key, entry.value)
            FROM jsonb_each(COALESCE(context.doc #> '{pricing,operations}', '{}'::jsonb)) AS entry
            WHERE context.definition->'allowed_operations' = '"all"'::jsonb
                OR COALESCE(context.definition->'allowed_operations', '[]'::jsonb) ? entry.key
        ), '{}'::jsonb),
        'rate_cards', COALESCE((
            SELECT jsonb_object_agg(cards.card_key,
                (cards.card - 'operations') || jsonb_build_object('operations', COALESCE((
                    SELECT jsonb_object_agg(entry.key, entry.value)
                    FROM jsonb_each(COALESCE(cards.card->'operations', '{}'::jsonb)) AS entry
                    WHERE context.definition->'allowed_operations' = '"all"'::jsonb
                        OR COALESCE(context.definition->'allowed_operations', '[]'::jsonb) ? entry.key
                ), '{}'::jsonb)))
            FROM cards
        ), '{}'::jsonb)
    ) FROM context
$$;

CREATE FUNCTION bursar.preview_catalog_rollout(
    p_document jsonb, p_rollout jsonb DEFAULT '{}'::jsonb
)
RETURNS TABLE (plan_key text, change text, accounts bigint, affected bigint, pinned bigint, rollout text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    IF NOT bursar.valid_plan_rollout(p_rollout) OR EXISTS (
        SELECT 1 FROM jsonb_object_keys(p_rollout) AS k
        WHERE NOT (p_document->'plans' ? k)
    ) THEN
        RAISE EXCEPTION 'invalid catalog rollout' USING ERRCODE = '22023';
    END IF;
    RETURN QUERY
    WITH active AS (
        SELECT source_document AS doc FROM bursar.catalog_revisions WHERE status = 'active'
    ), keys AS (
        SELECT jsonb_object_keys(p_document->'plans') AS key
        UNION
        SELECT a.plan_key FROM bursar.account_plan_assignments AS a
    ), counts AS (
        SELECT a.plan_key AS key, count(*) AS total,
            count(*) FILTER (WHERE bursar.effective_plan_configuration(r.source_document, a.plan_key)
                IS DISTINCT FROM bursar.effective_plan_configuration(p_document, a.plan_key)) AS changed,
            count(*) FILTER (WHERE a.catalog_revision_pinned
                AND bursar.effective_plan_configuration(r.source_document, a.plan_key)
                IS DISTINCT FROM bursar.effective_plan_configuration(p_document, a.plan_key)) AS pinned
        FROM bursar.account_plan_assignments AS a
        JOIN bursar.catalog_revisions AS r ON r.id = a.catalog_revision_id
        GROUP BY a.plan_key
    ), classified AS (
        SELECT keys.key,
            CASE WHEN NOT (p_document->'plans' ? keys.key) THEN 'removed'
                 WHEN NOT (COALESCE((SELECT doc->'plans' FROM active), '{}'::jsonb) ? keys.key) THEN 'new'
                 WHEN bursar.effective_plan_configuration((SELECT doc FROM active), keys.key)
                      IS DISTINCT FROM bursar.effective_plan_configuration(p_document, keys.key) THEN 'changed'
                 ELSE 'unchanged' END AS kind,
            counts.total, counts.changed, counts.pinned
        FROM keys LEFT JOIN counts ON counts.key = keys.key
    )
    SELECT c.key, c.kind, COALESCE(c.total, 0), COALESCE(c.changed, 0), COALESCE(c.pinned, 0),
        CASE WHEN c.kind = 'changed' THEN COALESCE(
            p_rollout->>c.key, p_document #>> ARRAY['plans', c.key, 'evolution', 'default_rollout'], 'immediate'
        ) END
    FROM classified AS c ORDER BY c.key;
END $$;

CREATE FUNCTION bursar.schedule_catalog_plan_rollout(
    p_catalog_revision_id uuid, p_rollout jsonb DEFAULT '{}'::jsonb
)
RETURNS integer LANGUAGE plpgsql SECURITY INVOKER SET search_path TO '' AS $$
DECLARE v_document jsonb; v_count integer;
BEGIN
    SELECT source_document INTO v_document FROM bursar.catalog_revisions
    WHERE id = p_catalog_revision_id AND status = 'active';
    IF NOT FOUND OR NOT bursar.valid_plan_rollout(p_rollout) OR EXISTS (
        SELECT 1 FROM jsonb_object_keys(p_rollout) AS k WHERE NOT (v_document->'plans' ? k)
    ) THEN
        RAISE EXCEPTION 'invalid catalog rollout' USING ERRCODE = '22023';
    END IF;
    PERFORM set_config('bursar.assignment_reason', 'catalog_revision_immediate', true);
    WITH candidates AS MATERIALIZED (
        SELECT a.account_id, a.plan_key, a.plan_id AS source_plan_id,
            a.catalog_revision_id AS source_revision_id, a.catalog_revision_pinned, target.id AS target_id,
            COALESCE(p_rollout->>a.plan_key, target.default_rollout) AS strategy,
            bursar.effective_plan_configuration(old.source_document, a.plan_key)
                IS DISTINCT FROM bursar.effective_plan_configuration(v_document, a.plan_key) AS changed,
            s.current_period_end
        FROM bursar.account_plan_assignments AS a
        JOIN bursar.catalog_revisions AS old ON old.id = a.catalog_revision_id
        LEFT JOIN bursar.catalog_plans AS target
          ON target.catalog_revision_id = p_catalog_revision_id AND target.plan_key = a.plan_key
        LEFT JOIN bursar.billing_subscriptions AS s
          ON s.id = a.subscription_id AND s.tenant_id = a.tenant_id
    ), actions AS MATERIALIZED (
        SELECT c.*, CASE
            WHEN c.target_id IS NULL OR c.catalog_revision_pinned OR NOT c.changed
                 OR c.strategy = 'new_assignments_only' THEN 'cancel'
            WHEN c.strategy = 'next_renewal' AND c.current_period_end > now() THEN 'schedule'
            ELSE 'immediate' END AS action
        FROM candidates AS c
    ), locked AS MATERIALIZED (
        SELECT account.id FROM bursar.credit_accounts AS account
        JOIN actions ON actions.account_id = account.id
        WHERE actions.action = 'immediate'
        ORDER BY account.id FOR UPDATE OF account
    ), canceled AS (
        UPDATE bursar.plan_assignment_changes AS pending SET state = 'canceled', error_message = NULL
        FROM actions WHERE pending.account_id = actions.account_id
          AND pending.change_kind = 'catalog_revision' AND pending.state = 'scheduled'
          AND actions.action <> 'schedule'
        RETURNING pending.id
    ), updated AS (
        UPDATE bursar.account_plan_assignments AS a
        SET plan_id = actions.target_id, catalog_revision_id = p_catalog_revision_id
        FROM actions JOIN locked ON locked.id = actions.account_id
        WHERE a.account_id = actions.account_id AND actions.action = 'immediate'
          AND NOT a.catalog_revision_pinned
          AND a.plan_id = actions.source_plan_id
          AND a.catalog_revision_id = actions.source_revision_id
          AND a.plan_key = actions.plan_key
        RETURNING a.account_id
    ), scheduled AS (
        INSERT INTO bursar.plan_assignment_changes(account_id, to_plan_key, change_kind, effective_at, reason)
        SELECT account_id, plan_key, 'catalog_revision', current_period_end, 'catalog_revision_next_renewal'
        FROM actions WHERE action = 'schedule'
        ON CONFLICT (account_id, change_kind) WHERE state = 'scheduled' DO UPDATE
        SET to_plan_key = EXCLUDED.to_plan_key, effective_at = EXCLUDED.effective_at,
            reason = EXCLUDED.reason, error_message = NULL
        RETURNING account_id
    )
    SELECT (SELECT count(*) FROM updated) + (SELECT count(*) FROM scheduled) INTO v_count;
    RETURN v_count;
END $$;

CREATE FUNCTION bursar.apply_due_plan_assignment_changes(p_limit integer DEFAULT 100)
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE c record; target bursar.catalog_plans; current_plan bursar.account_plan_assignments; n integer := 0;
BEGIN
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 1000 THEN
        RAISE EXCEPTION 'invalid batch size' USING ERRCODE = '22023';
    END IF;
    FOR c IN
        SELECT change.* FROM bursar.plan_assignment_changes AS change
        JOIN bursar.credit_accounts AS account ON account.id = change.account_id
        WHERE change.state = 'scheduled' AND change.effective_at <= now()
        ORDER BY change.effective_at, CASE change.change_kind WHEN 'catalog_revision' THEN 0 ELSE 1 END, change.id
        LIMIT p_limit FOR UPDATE OF account SKIP LOCKED
    LOOP
        SELECT * INTO c FROM bursar.plan_assignment_changes WHERE id = c.id AND state = 'scheduled' FOR UPDATE;
        IF NOT FOUND THEN CONTINUE; END IF;
        SELECT * INTO current_plan FROM bursar.account_plan_assignments WHERE account_id = c.account_id FOR UPDATE;
        SELECT p.* INTO target FROM bursar.catalog_plans AS p
        JOIN bursar.catalog_revisions AS r ON r.id = p.catalog_revision_id AND r.status = 'active'
        WHERE p.plan_key = c.to_plan_key;
        IF target.id IS NULL OR current_plan.account_id IS NULL
            OR (c.change_kind = 'catalog_revision'
                AND (current_plan.plan_key <> c.to_plan_key OR current_plan.catalog_revision_pinned)) THEN
            UPDATE bursar.plan_assignment_changes
            SET state = CASE WHEN c.change_kind = 'manual' AND target.id IS NULL THEN 'failed' ELSE 'canceled' END,
                error_message = CASE WHEN c.change_kind = 'manual' AND target.id IS NULL
                    THEN 'target plan is absent from the active catalog' END
            WHERE id = c.id;
            CONTINUE;
        END IF;
        UPDATE bursar.plan_assignment_changes SET state = 'applied', applied_at = now() WHERE id = c.id;
        PERFORM set_config('bursar.assignment_reason', c.reason, true);
        UPDATE bursar.account_plan_assignments
        SET plan_id = target.id, catalog_revision_id = target.catalog_revision_id, plan_key = target.plan_key,
            subscription_id = CASE WHEN c.change_kind = 'manual' THEN NULL ELSE subscription_id END,
            catalog_revision_pinned = CASE WHEN c.change_kind = 'manual' THEN false ELSE catalog_revision_pinned END,
            starts_at = CASE WHEN c.change_kind = 'manual' THEN c.effective_at ELSE starts_at END
        WHERE account_id = c.account_id;
        n := n + 1;
    END LOOP;
    RETURN n;
END $$;

CREATE FUNCTION bursar.move_plan_accounts(
    p_from_plan_key text, p_to_plan_key text, p_limit integer DEFAULT 1000
)
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE target bursar.catalog_plans; n integer;
BEGIN
    IF NOT bursar.is_nonempty_bounded_text(p_from_plan_key, 255)
       OR NOT bursar.is_nonempty_bounded_text(p_to_plan_key, 255)
       OR p_limit IS NULL OR p_limit < 1
       OR NOT EXISTS (SELECT 1 FROM bursar.catalog_plans WHERE plan_key = p_from_plan_key) THEN
        RAISE EXCEPTION 'invalid source plan or batch size' USING ERRCODE = '22023';
    END IF;
    SELECT p.* INTO target FROM bursar.catalog_plans AS p
    JOIN bursar.catalog_revisions AS r ON r.id = p.catalog_revision_id AND r.status = 'active'
    WHERE p.plan_key = p_to_plan_key;
    IF NOT FOUND THEN RAISE EXCEPTION 'unknown target plan' USING ERRCODE = '22023'; END IF;
    PERFORM set_config('bursar.assignment_reason', 'manual_plan_migration', true);
    WITH locked AS MATERIALIZED (
        SELECT account.id FROM bursar.credit_accounts AS account
        JOIN bursar.account_plan_assignments AS a ON a.account_id = account.id
        WHERE a.plan_key = p_from_plan_key AND a.plan_id <> target.id AND NOT a.catalog_revision_pinned
        ORDER BY account.id LIMIT p_limit FOR UPDATE OF account
    ), moved AS (
        UPDATE bursar.account_plan_assignments AS a
        SET plan_id = target.id, catalog_revision_id = target.catalog_revision_id, plan_key = target.plan_key
        FROM locked WHERE a.account_id = locked.id AND a.plan_key = p_from_plan_key
          AND a.plan_id <> target.id AND NOT a.catalog_revision_pinned
        RETURNING a.account_id
    ) SELECT count(*) INTO n FROM moved;
    RETURN n;
END $$;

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

    IF NOT FOUND OR EXISTS (
        SELECT 1 FROM bursar.catalog_offers AS current_offer
        WHERE current_offer.id = subscription_row.offer_id
          AND current_offer.offer_key = target_offer.offer_key
    ) THEN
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

        IF NOT EXISTS (
            SELECT 1
            FROM bursar.catalog_offers AS current_offer
            JOIN bursar.catalog_offers AS change_offer
              ON change_offer.id IN (change_row.from_offer_id, change_row.to_offer_id)
             AND change_offer.offer_key = current_offer.offer_key
            WHERE current_offer.id = subscription_row.offer_id
        )
        THEN
            RETURN false;
        END IF;

        UPDATE bursar.billing_subscriptions
        SET offer_id = change_row.to_offer_id,
            catalog_revision_id = change_row.to_catalog_revision_id
        WHERE id = change_row.subscription_id
          AND EXISTS (
              SELECT 1 FROM bursar.catalog_offers AS current_offer
              JOIN bursar.catalog_offers AS from_offer
                ON from_offer.id = change_row.from_offer_id
               AND from_offer.offer_key = current_offer.offer_key
              WHERE current_offer.id = subscription_row.offer_id
          );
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

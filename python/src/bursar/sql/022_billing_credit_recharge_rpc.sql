-- Migration: 022_billing_credit_recharge_rpc.sql
-- Purpose: Define billing credit grants, refunds, recharge profiles, and preferences.
-- Depends on: Payments, subscriptions, top-ups, refunds, profiles, and catalog policy.
-- Security: SECURITY DEFINER RPCs enforce tenant scope, provider-environment
--   identity where applicable, monetary bounds, replay rules, and subject ownership.

-- === Billing grants and refunds ===

-- Create or return a credit grant after validating settled top-up money or
-- subscription eligibility; replay lookup uses payment/top-up or billing-event identity.

CREATE FUNCTION bursar.create_billing_credit_grant(
    p_payment_id uuid,
    p_subscription_id uuid,
    p_topup_id uuid,
    p_configured_credits numeric,
    p_quantity integer,
    p_billing_event_id uuid DEFAULT NULL
)
RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_id uuid;

    v_subject uuid;

    v_revision uuid;

    v_existing bursar.billing_credit_grants;
    v_expected_credits numeric;
    v_quantity_min integer;
    v_quantity_max integer;
    v_configured_credits numeric;
    v_provider text;
    v_provider_environment text;
    v_cycle_reference text;

BEGIN
    v_configured_credits := round(p_configured_credits, 6);

    IF (
           p_topup_id IS NOT NULL
           AND (
               p_payment_id IS NULL
               OR p_subscription_id IS NOT NULL
           )
       )
       OR (
           p_topup_id IS NULL
           AND p_subscription_id IS NULL
       )
       OR NOT bursar.is_credit_numeric(v_configured_credits)
       OR v_configured_credits <= 0
       OR p_quantity <= 0
       OR NOT bursar.is_credit_numeric(
           v_configured_credits * p_quantity
       )
    THEN
        RAISE EXCEPTION 'invalid billing credit grant' USING ERRCODE='22023';

    END IF;

    IF p_topup_id IS NOT NULL THEN
        -- Serialize all deliveries for the same payment before checking its
        -- durable purchase identity, including across catalog revisions.
        PERFORM 1 FROM bursar.billing_payments
        WHERE id = p_payment_id FOR UPDATE;

        SELECT grant_row.* INTO v_existing
        FROM bursar.billing_credit_grants AS grant_row
        WHERE grant_row.payment_id = p_payment_id
          AND grant_row.grant_key = 'default'
        FOR UPDATE;

        IF FOUND THEN
            IF p_billing_event_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM bursar.billing_events AS event
                JOIN bursar.billing_payments AS payment
                  ON payment.id = p_payment_id
                 AND payment.provider = event.provider
                 AND payment.provider_environment = event.provider_environment
                WHERE event.id = p_billing_event_id AND event.status = 'processing'
            ) THEN
                RAISE EXCEPTION 'invalid top-up billing event' USING ERRCODE='22023';
            END IF;
            IF v_existing.configured_credits <> v_configured_credits
               OR v_existing.quantity <> p_quantity
               OR v_existing.topup_id <> p_topup_id
            THEN
                RAISE EXCEPTION 'billing grant identity conflict' USING ERRCODE='23505';
            END IF;
            IF p_billing_event_id IS NOT NULL
               AND NOT bursar.attribute_billing_event_subject(p_billing_event_id, v_existing.subject_id)
            THEN
                RAISE EXCEPTION 'billing event missing for grant' USING ERRCODE='23503';
            END IF;
            RETURN v_existing.id;
        END IF;

        SELECT
            p.subject_id,
            p.provider,
            p.provider_environment,
            t.catalog_revision_id,
            t.credits_per_unit,
            t.min_quantity,
            t.max_quantity
        INTO
            v_subject,
            v_provider,
            v_provider_environment,
            v_revision,
            v_expected_credits,
            v_quantity_min,
            v_quantity_max
        FROM bursar.billing_payments p
        JOIN bursar.catalog_topups t ON t.id=p_topup_id
        WHERE p.id = p_payment_id
          AND p.purpose = 'credit_topup'
          AND p.status = 'succeeded'
          AND p.currency = t.currency
          AND (p.amount_minor::numeric + CASE WHEN t.tax_behavior = 'inclusive' THEN p.tax_minor::numeric ELSE 0 END) =
              t.amount_minor::numeric * p_quantity;

        IF NOT FOUND
           OR v_configured_credits <> v_expected_credits
           OR p_quantity NOT BETWEEN v_quantity_min AND v_quantity_max
        THEN
            RAISE EXCEPTION 'invalid payment grant' USING ERRCODE='22023';
        END IF;

        UPDATE bursar.billing_payments SET topup_id = p_topup_id
        WHERE id = p_payment_id AND (topup_id IS NULL OR topup_id = p_topup_id);
        IF NOT FOUND THEN
            RAISE EXCEPTION 'payment top-up identity conflict' USING ERRCODE='23505';
        END IF;

        IF p_billing_event_id IS NOT NULL
           AND NOT EXISTS (
               SELECT 1
               FROM bursar.billing_events AS billing_event
               WHERE billing_event.id = p_billing_event_id
                 AND billing_event.provider = v_provider
                 AND billing_event.provider_environment =
                     v_provider_environment
                 AND billing_event.status = 'processing'
           )
        THEN
            RAISE EXCEPTION 'invalid top-up billing event'
                USING ERRCODE = '22023';
        END IF;

        SELECT * INTO v_existing
        FROM bursar.billing_credit_grants
        WHERE payment_id=p_payment_id AND topup_id=p_topup_id
        FOR UPDATE;

    ELSE
        -- Serialize grants per subscription and identify a paid cycle by its
        -- immutable payment or invoice, never the mutable subscription period.
        PERFORM 1 FROM bursar.billing_subscriptions
        WHERE id = p_subscription_id FOR UPDATE;
        SELECT
            subscription.subject_id,
            subscription.catalog_revision_id,
            offer.cycle_grant_amount,
            billing_event.cycle_reference
        INTO v_subject, v_revision, v_expected_credits, v_cycle_reference
        FROM bursar.billing_subscriptions AS subscription
        JOIN bursar.catalog_offers AS offer
          ON offer.id = subscription.offer_id
         AND offer.catalog_revision_id =
             subscription.catalog_revision_id
        JOIN bursar.billing_events AS billing_event
          ON billing_event.id = p_billing_event_id
         AND billing_event.provider = subscription.provider
         AND billing_event.provider_environment =
             subscription.provider_environment
         AND billing_event.status = 'processing'
        WHERE subscription.id = p_subscription_id
          AND subscription.status IN (
              'trialing', 'active', 'past_due'
          );

        IF NOT FOUND
           OR p_topup_id IS NOT NULL
           OR p_billing_event_id IS NULL
           OR v_expected_credits IS NULL
           OR v_cycle_reference IS NULL
           OR (v_cycle_reference LIKE 'payment:%') <> (p_payment_id IS NOT NULL)
           OR v_configured_credits <> v_expected_credits
           OR p_quantity <> 1
        THEN
            RAISE EXCEPTION 'invalid subscription grant' USING ERRCODE='22023';

        END IF;

        IF p_payment_id IS NOT NULL
           AND NOT EXISTS (
               SELECT 1
               FROM bursar.billing_payments AS payment
               JOIN bursar.billing_subscriptions AS subscription
                 ON subscription.id = p_subscription_id
                AND subscription.subject_id = payment.subject_id
                AND subscription.provider = payment.provider
                AND subscription.provider_environment =
                    payment.provider_environment
               WHERE payment.id = p_payment_id
                 AND payment.purpose = 'subscription'
                 AND payment.status = 'succeeded'
                 AND v_cycle_reference = 'payment:' || payment.provider_payment_id
           )
        THEN
            RAISE EXCEPTION 'invalid subscription payment grant'
                USING ERRCODE='22023';
        END IF;

        SELECT * INTO v_existing
        FROM bursar.billing_credit_grants
        WHERE subscription_id=p_subscription_id AND cycle_reference=v_cycle_reference
        FOR UPDATE;

    END IF;

    IF p_billing_event_id IS NOT NULL
       AND NOT bursar.attribute_billing_event_subject(
           p_billing_event_id,
           v_subject
       )
    THEN
        RAISE EXCEPTION 'billing event missing for grant'
            USING ERRCODE = '23503';
    END IF;

    IF v_existing.id IS NOT NULL THEN
        IF v_existing.configured_credits<>v_configured_credits
           OR v_existing.quantity<>p_quantity
           OR v_existing.subject_id<>v_subject
        THEN
            RAISE EXCEPTION 'billing grant identity conflict' USING ERRCODE='23505';

        END IF;

        RETURN v_existing.id;

    END IF;

    INSERT INTO bursar.billing_credit_grants(
        payment_id,subject_id,topup_id,subscription_id,catalog_revision_id,
        configured_credits,quantity,billing_event_id,cycle_reference
    )
    VALUES (
        p_payment_id,v_subject,p_topup_id,p_subscription_id,v_revision,
        v_configured_credits,p_quantity,p_billing_event_id,v_cycle_reference
    )
    RETURNING id INTO v_id;

    RETURN v_id;

END $$;

-- Reconcile a provider refund only when payment subject and currency match,
-- preserving monotonic provider state and bounded refundable amount.
CREATE FUNCTION bursar.upsert_billing_refund(
    p_payment_id uuid,
    p_provider_refund_id text,
    p_amount_minor bigint,
    p_status text,
    p_reason text,
    p_provider_updated_at timestamptz,
    p_expected_subject_id uuid,
    p_expected_currency text,
    p_metadata jsonb
)
RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_id uuid;

    v_provider text;

    v_currency text;
    v_subject_id uuid;
    v_environment text;
    v_existing bursar.billing_refunds;
    v_metadata jsonb;
    v_reason text;

BEGIN
    IF p_payment_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_provider_refund_id, 255)
       OR NOT bursar.is_positive_safe_integer(p_amount_minor)
       OR p_status IS NULL
       OR p_status NOT IN ('pending', 'succeeded', 'failed', 'canceled')
       OR NOT bursar.is_finite_timestamptz(p_provider_updated_at)
       OR NOT bursar.is_bounded_json_object(p_metadata, 16384)
       OR (
           p_reason IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_reason, 2048)
       )
    THEN
        RAISE EXCEPTION 'invalid refund state' USING ERRCODE='22023';
    END IF;

    SELECT provider,provider_environment,currency,subject_id
    INTO v_provider,v_environment,v_currency,v_subject_id
    FROM bursar.billing_payments
    WHERE id=p_payment_id;

    IF NOT FOUND THEN RAISE EXCEPTION 'payment missing' USING ERRCODE='23503';
    END IF;

    PERFORM 1
    FROM bursar.subjects
    WHERE id = v_subject_id
    FOR UPDATE;

    IF p_expected_subject_id IS NOT NULL
       AND p_expected_subject_id <> v_subject_id
    THEN
        RAISE EXCEPTION 'refund subject does not match payment'
            USING ERRCODE='23514';
    END IF;

    IF p_expected_currency IS NOT NULL
       AND upper(p_expected_currency) <> v_currency
    THEN
        RAISE EXCEPTION 'refund currency does not match payment'
            USING ERRCODE='23514';
    END IF;

    IF p_expected_currency IS NOT NULL
       AND p_expected_currency !~ '^[A-Z]{3}$'
    THEN
        RAISE EXCEPTION 'invalid refund currency'
            USING ERRCODE='22023';
    END IF;

    v_metadata := CASE
        WHEN bursar.is_subject_pseudonymized(v_subject_id) THEN '{}'::jsonb
        ELSE p_metadata
    END;
    v_reason := CASE
        WHEN bursar.is_subject_pseudonymized(v_subject_id) THEN NULL
        ELSE p_reason
    END;

    INSERT INTO bursar.billing_refunds(
        payment_id,provider,provider_environment,provider_refund_id,
        amount_minor,currency,status,reason,metadata,provider_updated_at
    )
    VALUES (
        p_payment_id,v_provider,v_environment,p_provider_refund_id,
        p_amount_minor,v_currency,p_status,v_reason,v_metadata,p_provider_updated_at
    )
    ON CONFLICT (
        tenant_id,
        provider,
        provider_environment,
        provider_refund_id
    ) DO UPDATE
    SET status=EXCLUDED.status,
        reason=EXCLUDED.reason,
        metadata=EXCLUDED.metadata,
        provider_updated_at=EXCLUDED.provider_updated_at
    WHERE billing_refunds.payment_id=EXCLUDED.payment_id
      AND billing_refunds.currency=EXCLUDED.currency
      AND billing_refunds.amount_minor=EXCLUDED.amount_minor
      AND NOT (billing_refunds.status = 'succeeded' AND EXCLUDED.status <> 'succeeded')
      AND EXCLUDED.provider_updated_at > billing_refunds.provider_updated_at
    RETURNING id INTO v_id;

    IF v_id IS NULL THEN
        SELECT *
        INTO v_existing
        FROM bursar.billing_refunds
        WHERE provider = v_provider
          AND provider_environment = v_environment
          AND provider_refund_id = p_provider_refund_id;

        IF NOT FOUND
           OR ROW(
               v_existing.payment_id,
               v_existing.amount_minor,
               v_existing.currency
           ) IS DISTINCT FROM ROW(
               p_payment_id,
               p_amount_minor,
               v_currency
           )
        THEN
            RAISE EXCEPTION 'refund identity conflict' USING ERRCODE='23505';
        END IF;

        IF v_existing.provider_updated_at = p_provider_updated_at
           AND NOT (v_existing.status = 'succeeded' AND p_status <> 'succeeded')
           AND ROW(v_existing.status, v_existing.reason, v_existing.metadata)
               IS DISTINCT FROM ROW(p_status, v_reason, v_metadata)
        THEN
            RAISE EXCEPTION
                'conflicting refund state at provider timestamp'
                USING ERRCODE='23514';
        END IF;

        v_id := v_existing.id;
    END IF;

    RETURN v_id;

END $$;

-- === Auto-recharge policy ===

-- Enable or revise a subject's environment-specific recharge profile only when
-- active catalog policy permits it; disabling does not require an active catalog.
CREATE FUNCTION bursar.upsert_auto_recharge_profile(
    p_subject_id uuid,
    p_enabled boolean,
    p_provider text,
    p_topup_id uuid,
    p_quantity integer,
    p_threshold numeric,
    p_max_charges_per_window integer,
    p_window_unit text,
    p_window_count integer,
    p_window_anchor text,
    p_window_timezone text,
    p_armed boolean DEFAULT TRUE,
    p_state text DEFAULT 'active'
)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_revision uuid;

    v_topup_key text;
    v_amount_minor bigint;

    v_policy record;
    v_environment text:=bursar.current_provider_environment();
    v_threshold numeric;

BEGIN
    IF p_subject_id IS NULL OR p_enabled IS NULL THEN
        RAISE EXCEPTION 'invalid auto-recharge state' USING ERRCODE='22023';
    END IF;

    -- Disabling an existing profile must not depend on the active catalog.
    -- The previous implementation dereferenced the policy record below even
    -- for this branch, which PostgreSQL reports as "record v_policy is not
    -- assigned yet" when the profile is toggled off.
    IF NOT p_enabled THEN
        UPDATE bursar.billing_auto_recharge_profiles
        SET enabled = false,
            armed = true,
            state = 'disabled'
        WHERE subject_id = p_subject_id
          AND provider_environment = v_environment;
        RETURN true;
    END IF;

    IF bursar.is_subject_pseudonymized(p_subject_id) THEN
        RAISE EXCEPTION 'pseudonymized subject cannot enable auto-recharge'
            USING ERRCODE = '55000';
    END IF;

    IF p_armed IS NULL
       OR p_state IS NULL
       OR p_state NOT IN ('active', 'paused')
       OR NOT bursar.is_nonempty_bounded_text(p_provider, 100)
       OR p_topup_id IS NULL
       OR p_quantity IS NULL
       OR NOT bursar.is_finite_numeric(p_threshold)
       OR p_max_charges_per_window IS NULL
       OR p_window_unit IS NULL
       OR p_window_count IS NULL
       OR p_window_anchor IS NULL
       OR p_window_timezone IS NULL
    THEN
        RAISE EXCEPTION 'invalid enabled auto-recharge state' USING ERRCODE='22023';
    END IF;

    v_threshold := round(p_threshold, 6);

    IF NOT bursar.is_credit_numeric(v_threshold) OR v_threshold < 0 THEN
        RAISE EXCEPTION 'invalid auto-recharge threshold'
            USING ERRCODE='22023';
    END IF;

    -- Retry is a state transition, not a new enrollment. Keep the original
    -- catalog identity and all financial/failure history for pending attempts.
    SELECT t.catalog_revision_id,t.topup_key,t.amount_minor
    INTO v_revision,v_topup_key,v_amount_minor
    FROM bursar.catalog_topups t
    JOIN bursar.catalog_revisions r ON r.id=t.catalog_revision_id AND r.status='active'
    WHERE t.id=p_topup_id;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'auto-recharge top-up is not active' USING ERRCODE='22023';

    END IF;

    SELECT policy.* INTO v_policy
    FROM bursar.catalog_auto_recharge_policies AS policy
    WHERE policy.catalog_revision_id = v_revision;

    IF NOT FOUND
       OR NOT (v_topup_key=ANY(v_policy.eligible_topup_keys))
       OR p_quantity NOT BETWEEN v_policy.quantity_min AND v_policy.quantity_max
       OR v_threshold NOT BETWEEN v_policy.balance_min AND v_policy.balance_max
       OR p_max_charges_per_window <> v_policy.max_purchases
       OR p_window_unit <> v_policy.period_unit
       OR p_window_count <> v_policy.period_count
       OR p_window_anchor <> v_policy.period_anchor
       OR p_window_timezone <> v_policy.period_timezone
       OR (
           v_policy.max_charge_minor IS NOT NULL
           AND v_amount_minor::numeric * p_quantity
                > v_policy.max_charge_minor
       )
       OR v_amount_minor::numeric * p_quantity > 9007199254740991
       OR NOT EXISTS (
           SELECT 1
           FROM bursar.catalog_provider_refs AS provider_ref
           WHERE provider_ref.catalog_revision_id = v_revision
             AND provider_ref.provider_environment = v_environment
             AND provider_ref.provider = p_provider
             AND provider_ref.object_type = 'topup'
             AND provider_ref.object_key = v_topup_key
       )
    THEN
        RAISE EXCEPTION 'auto-recharge profile does not match active catalog policy' USING ERRCODE='22023';

    END IF;

    INSERT INTO bursar.subjects(id)
    VALUES (p_subject_id)
    ON CONFLICT (tenant_id, id) DO NOTHING;

    PERFORM 1
    FROM bursar.subjects
    WHERE id = p_subject_id
    FOR UPDATE;

    IF bursar.is_subject_pseudonymized(p_subject_id) THEN
        RAISE EXCEPTION 'pseudonymized subject cannot enable auto-recharge'
            USING ERRCODE = '55000';
    END IF;

    INSERT INTO bursar.billing_auto_recharge_profiles(
        subject_id,enabled,armed,state,provider,provider_environment,
        catalog_revision_id,topup_id,quantity,threshold,rearm_above,
        max_consecutive_failures
    )
    VALUES (
        p_subject_id,true,p_armed,p_state,
        p_provider,v_environment,v_revision,p_topup_id,p_quantity,v_threshold,
        v_policy.rearm_above,
        v_policy.max_consecutive_failures
    )
    ON CONFLICT (tenant_id, subject_id, provider_environment) DO UPDATE
    SET enabled=EXCLUDED.enabled,
        armed=EXCLUDED.armed,
        provider=EXCLUDED.provider,
        provider_environment=EXCLUDED.provider_environment,
        catalog_revision_id=EXCLUDED.catalog_revision_id,
        topup_id=EXCLUDED.topup_id,
        quantity=EXCLUDED.quantity,
        threshold=EXCLUDED.threshold,
        rearm_above=EXCLUDED.rearm_above,
        max_consecutive_failures=EXCLUDED.max_consecutive_failures,
        state=EXCLUDED.state;

    RETURN true;

END $$;

-- Resume a saved enrollment only while its terms remain eligible.
CREATE FUNCTION bursar.resume_auto_recharge_profile(
    p_subject_id uuid, p_provider text, p_topup_id uuid, p_quantity integer, p_threshold numeric
)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_environment text := bursar.current_provider_environment();
    v_profile bursar.billing_auto_recharge_profiles;
    v_threshold numeric := round(p_threshold, 6);
BEGIN
    PERFORM pg_advisory_xact_lock_shared(hashtextextended(
        'bursar.tenant:' || bursar.require_tenant_id()::text || ':catalog.active', 0
    ));
    SELECT * INTO v_profile FROM bursar.billing_auto_recharge_profiles
    WHERE subject_id = p_subject_id AND provider_environment = v_environment
    FOR UPDATE;
    IF NOT FOUND OR NOT v_profile.enabled
       OR ROW(v_profile.provider, v_profile.topup_id, v_profile.quantity, v_profile.threshold)
          IS DISTINCT FROM ROW(p_provider, p_topup_id, p_quantity, v_threshold)
       OR NOT EXISTS (SELECT 1 FROM bursar.auto_recharge_eligible_policy(v_profile))
    THEN
        RETURN false;
    END IF;
    UPDATE bursar.billing_auto_recharge_profiles
    SET state = 'active', armed = true, last_attempt_at = NULL
    WHERE subject_id = p_subject_id AND provider_environment = v_environment;
    RETURN true;
END $$;

-- === Billing preferences ===

-- Replace the tenant-owned subject's notification and payment preference flags.
CREATE FUNCTION bursar.upsert_billing_preferences(
    p_subject_id uuid,
    p_auto_recharge boolean,
    p_overage_protection boolean,
    p_email_notifications boolean,
    p_usage_alerts boolean,
    p_invoice_reminders boolean
)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    IF p_subject_id IS NULL
       OR p_auto_recharge IS NULL
       OR p_overage_protection IS NULL
       OR p_email_notifications IS NULL
       OR p_usage_alerts IS NULL
       OR p_invoice_reminders IS NULL
    THEN
        RAISE EXCEPTION 'invalid billing preferences' USING ERRCODE='22023';
    END IF;

    INSERT INTO bursar.subjects(id)
    VALUES (p_subject_id)
    ON CONFLICT (tenant_id, id) DO NOTHING;

    PERFORM 1
    FROM bursar.subjects
    WHERE id = p_subject_id
    FOR UPDATE;

    INSERT INTO bursar.billing_preferences(
        subject_id,auto_recharge,overage_protection,email_notifications,
        usage_alerts,invoice_reminders
    )
    VALUES (
        p_subject_id,
        CASE
            WHEN bursar.is_subject_pseudonymized(p_subject_id) THEN false
            ELSE p_auto_recharge
        END,
        p_overage_protection,
        CASE
            WHEN bursar.is_subject_pseudonymized(p_subject_id) THEN false
            ELSE p_email_notifications
        END,
        CASE
            WHEN bursar.is_subject_pseudonymized(p_subject_id) THEN false
            ELSE p_usage_alerts
        END,
        CASE
            WHEN bursar.is_subject_pseudonymized(p_subject_id) THEN false
            ELSE p_invoice_reminders
        END
    )
    ON CONFLICT (tenant_id, subject_id) DO UPDATE
    SET auto_recharge=EXCLUDED.auto_recharge,
        overage_protection=EXCLUDED.overage_protection,
        email_notifications=EXCLUDED.email_notifications,
        usage_alerts=EXCLUDED.usage_alerts,
        invoice_reminders=EXCLUDED.invoice_reminders;

    RETURN true;

END $$;

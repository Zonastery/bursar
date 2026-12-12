-- Migration: 022_billing_credit_recharge_rpc.sql
-- Purpose: Define billing credit grants, refunds, recharge profiles, and preferences.
-- Depends on: Payments, subscriptions, top-ups, refunds, profiles, and catalog policy.
-- Security: SECURITY DEFINER RPCs enforce tenant scope, provider-environment
--   identity where applicable, monetary bounds, replay rules, and subject ownership.

-- === Billing grants and refunds ===

-- A payment funds one purchase. A subscription cycle can instead be identified
-- by an invoice or renewal event. Serialize on the relevant parent in either case.
CREATE FUNCTION bursar.grant_billing_credit(
    p_payment_id uuid,
    p_subscription_id uuid,
    p_topup_id uuid,
    p_configured_credits numeric,
    p_quantity integer,
    p_billing_event_id uuid DEFAULT NULL
)
RETURNS TABLE (
    ledger_entry_id uuid,
    balance_after numeric,
    replayed boolean,
    error_code text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_id uuid;
    v_subject uuid;
    v_revision uuid;
    v_offer uuid;
    v_payment bursar.billing_payments;
    v_existing bursar.billing_credit_grants;
    v_expected_credits numeric;
    v_configured_credits numeric := round(p_configured_credits, 6);
    v_cycle_reference text;
    v_result record;
    v_bucket text;
    v_kind bursar.ledger_entry_kind;
    v_expiry_policy jsonb;
    v_expires_at timestamptz;
    v_lot_behavior text := 'separate_lots';
    v_new_lot uuid;
    v_target_lot uuid;
    v_lot_amount numeric;
    v_source_type text := CASE WHEN p_topup_id IS NULL THEN 'subscription_cycle' ELSE 'topup' END;
    v_account uuid;
    v_cycle_renewal text;
    v_prior_lot record;
BEGIN
    IF (p_topup_id IS NULL) = (p_subscription_id IS NULL)
       OR (p_topup_id IS NOT NULL AND p_payment_id IS NULL)
       OR NOT bursar.is_credit_numeric(v_configured_credits)
       OR v_configured_credits <= 0
       OR p_quantity IS NULL OR p_quantity <= 0
       OR NOT bursar.is_credit_numeric(v_configured_credits * p_quantity)
    THEN
        RAISE EXCEPTION 'invalid billing credit grant' USING ERRCODE='22023';
    END IF;

    -- Match the subject-first order of the parent upserts and the ledger.
    -- A concurrent refund or pseudonymization must never hold the opposite lock.
    PERFORM 1 FROM bursar.subjects
    WHERE id = CASE WHEN p_topup_id IS NOT NULL THEN
        (SELECT subject_id FROM bursar.billing_payments WHERE id = p_payment_id)
    ELSE
        (SELECT subject_id FROM bursar.billing_subscriptions WHERE id = p_subscription_id)
    END
    FOR UPDATE;

    IF p_topup_id IS NOT NULL THEN
        SELECT * INTO v_payment
        FROM bursar.billing_payments
        WHERE id = p_payment_id
          AND provider_environment = bursar.current_provider_environment()
          AND purpose = 'credit_topup'
        FOR UPDATE;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'invalid payment grant' USING ERRCODE='22023';
        END IF;
        v_subject := v_payment.subject_id;
        v_kind := 'purchase';

        IF p_billing_event_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM bursar.billing_events AS event
            WHERE event.id = p_billing_event_id
              AND event.provider = v_payment.provider
              AND event.provider_environment = v_payment.provider_environment
              AND event.event_type = 'payment.succeeded'
              AND event.settlement_reference = 'payment:' || v_payment.provider_payment_id
              AND event.status = 'processing'
              AND event.claim_expires_at > clock_timestamp()
        ) THEN
            RAISE EXCEPTION 'invalid top-up billing event' USING ERRCODE='22023';
        END IF;

        -- A later refund must not obscure the original purchase on replay.
        SELECT * INTO v_existing
        FROM bursar.billing_credit_grants
        WHERE payment_id = p_payment_id;

        IF NOT FOUND THEN
            SELECT t.catalog_revision_id, t.bucket_key, t.expiry_policy, t.lot_behavior
            INTO v_revision, v_bucket, v_expiry_policy, v_lot_behavior
            FROM bursar.catalog_topups AS t
            WHERE t.id = p_topup_id
              AND v_payment.status = 'succeeded'
              AND v_payment.currency = t.currency
              AND t.credits_per_unit = v_configured_credits
              AND p_quantity BETWEEN t.min_quantity AND t.max_quantity
              AND v_payment.amount_minor::numeric
                  + CASE WHEN t.tax_behavior = 'inclusive' THEN v_payment.tax_minor ELSE 0 END
                  = t.amount_minor::numeric * p_quantity;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'invalid payment grant' USING ERRCODE='22023';
            END IF;

            IF v_payment.topup_id IS NULL THEN
                UPDATE bursar.billing_payments SET topup_id = p_topup_id WHERE id = p_payment_id;
            ELSIF v_payment.topup_id <> p_topup_id THEN
                RAISE EXCEPTION 'payment top-up identity conflict' USING ERRCODE='23505';
            END IF;
        END IF;
    ELSE
        SELECT subscription.subject_id, subscription.catalog_revision_id,
               subscription.offer_id, offer.cycle_grant_amount, billing_event.cycle_reference,
               offer.cycle_grant_bucket_key, offer.cycle_grant_expiry_policy, offer.cycle_grant_renewal
        INTO v_subject, v_revision, v_offer, v_expected_credits, v_cycle_reference,
             v_bucket, v_expiry_policy, v_cycle_renewal
        FROM bursar.billing_subscriptions AS subscription
        JOIN bursar.catalog_offers AS offer
          ON offer.id = subscription.offer_id
        JOIN bursar.billing_events AS billing_event
          ON billing_event.id = p_billing_event_id
         AND billing_event.provider = subscription.provider
         AND billing_event.provider_environment = subscription.provider_environment
         AND billing_event.status = 'processing'
         AND billing_event.claim_expires_at > clock_timestamp()
        WHERE subscription.id = p_subscription_id
          AND subscription.provider_environment = bursar.current_provider_environment()
          AND subscription.status IN ('trialing', 'active', 'past_due')
        FOR UPDATE OF subscription;

        IF NOT FOUND
           OR v_cycle_reference IS NULL
           OR (v_cycle_reference LIKE 'payment:%') <> (p_payment_id IS NOT NULL)
           OR p_quantity <> 1
        THEN
            RAISE EXCEPTION 'invalid subscription grant' USING ERRCODE='22023';
        END IF;

        IF p_payment_id IS NOT NULL AND NOT EXISTS (
            SELECT 1
            FROM bursar.billing_payments AS payment
            JOIN bursar.billing_subscriptions AS subscription
              ON subscription.id = p_subscription_id
             AND subscription.subject_id = payment.subject_id
             AND subscription.provider = payment.provider
             AND subscription.provider_environment = payment.provider_environment
            WHERE payment.id = p_payment_id
              AND payment.purpose = 'subscription'
              AND payment.status = 'succeeded'
              AND v_cycle_reference = 'payment:' || payment.provider_payment_id
        ) THEN
            RAISE EXCEPTION 'invalid subscription payment grant' USING ERRCODE='22023';
        END IF;

        SELECT * INTO v_existing
        FROM bursar.billing_credit_grants
        WHERE subscription_id = p_subscription_id AND cycle_reference = v_cycle_reference;

        -- A replay uses the original cycle even after an offer change.
        IF NOT FOUND AND v_configured_credits IS DISTINCT FROM v_expected_credits THEN
            RAISE EXCEPTION 'invalid subscription grant' USING ERRCODE='22023';
        END IF;
        v_kind := 'grant';
    END IF;

    IF p_billing_event_id IS NOT NULL
       AND NOT bursar.attribute_billing_event_subject(p_billing_event_id, v_subject)
    THEN
        RAISE EXCEPTION 'billing event missing for grant' USING ERRCODE = '23503';
    END IF;

    IF v_existing.id IS NOT NULL THEN
        IF ROW(v_existing.subject_id, v_existing.payment_id, v_existing.topup_id,
               v_existing.configured_credits, v_existing.quantity)
           IS DISTINCT FROM ROW(v_subject, p_payment_id, p_topup_id, v_configured_credits, p_quantity)
        THEN
            RAISE EXCEPTION 'billing grant identity conflict' USING ERRCODE='23505';
        END IF;
        RETURN QUERY
        SELECT e.id, e.balance_after::numeric, TRUE, NULL::text
        FROM bursar.credit_ledger_entries AS e
        WHERE e.id = v_existing.ledger_entry_id;
        RETURN;
    END IF;

    IF v_bucket IS NULL OR v_expiry_policy IS NULL THEN
        SELECT b.bucket_key, COALESCE(v_expiry_policy, b.expiry_policy)
        INTO v_bucket, v_expiry_policy
        FROM bursar.catalog_buckets AS b
        WHERE b.catalog_revision_id = v_revision
          AND CASE WHEN v_bucket IS NULL THEN b.is_default ELSE b.bucket_key = v_bucket END;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'missing billing grant bucket' USING ERRCODE = '23514';
        END IF;
    END IF;

    -- The locked payment or subscription identifies the replay. Use a bounded
    -- internal key for the ledger, then insert the complete immutable receipt.
    v_id := bursar.uuid_v7();
    v_expires_at := bursar.expiry_policy_at(v_subject, v_revision, v_expiry_policy, now(), p_subscription_id);
    SELECT * INTO STRICT v_result
    FROM bursar.post_credit(
        v_subject, v_kind, v_configured_credits * p_quantity, 'billing_grant',
        'billing:grant:' || v_id::text, jsonb_build_object('grant_id', v_id),
        v_bucket, v_revision, v_expires_at, NULL
    );
    IF v_result.error_code IS NOT NULL THEN
        RAISE EXCEPTION 'billing grant posting failed: %', v_result.error_code USING ERRCODE = '23514';
    END IF;

    INSERT INTO bursar.billing_credit_grants(
        id, payment_id, subject_id, topup_id, subscription_id, offer_id, catalog_revision_id,
        configured_credits, quantity, billing_event_id, cycle_reference, expiry_policy_snapshot, ledger_entry_id
    )
    VALUES (
        v_id, p_payment_id, v_subject, p_topup_id, p_subscription_id, v_offer, v_revision,
        v_configured_credits, p_quantity, p_billing_event_id, v_cycle_reference, v_expiry_policy, v_result.entry_id
    );

    UPDATE bursar.credit_lots
    SET source_type = v_source_type, expiry_policy_snapshot = v_expiry_policy
    WHERE source_entry_id = v_result.entry_id
    RETURNING id, account_id, granted INTO v_new_lot, v_account, v_lot_amount;

    IF FOUND THEN
        UPDATE bursar.credit_lot_sources AS source
        SET source_type = v_source_type
        WHERE source.ledger_entry_id = v_result.entry_id;
    END IF;

    IF v_new_lot IS NOT NULL AND v_lot_behavior = 'merge_and_refresh' THEN
        SELECT id INTO v_target_lot
        FROM bursar.credit_lots
        WHERE account_id=v_account
          AND catalog_revision_id=v_revision
          AND bucket_key=v_bucket
          -- Renewal and cancellation can revoke an entire cycle lot.
          AND source_type <> 'subscription_cycle'
          AND id<>v_new_lot
          AND consumed<granted
          AND (expires_at IS NULL OR expires_at>now())
        ORDER BY created_at DESC,id DESC
        LIMIT 1
        FOR UPDATE;

        IF v_target_lot IS NOT NULL THEN
            DELETE FROM bursar.credit_lots WHERE id=v_new_lot;

            UPDATE bursar.credit_lots
            SET granted=granted+v_lot_amount,
                expires_at=v_expires_at,
                expiry_policy_snapshot=v_expiry_policy
            WHERE id=v_target_lot;

            INSERT INTO bursar.credit_lot_sources(
                lot_id,ledger_entry_id,amount,source_type
            )
            VALUES(
                v_target_lot,v_result.entry_id,v_lot_amount,
                'topup'
            );
        END IF;
    END IF;

    IF v_cycle_renewal = 'replace_previous' THEN
        FOR v_prior_lot IN
            SELECT
                lot.id,
                lot.granted - lot.consumed AS amount
            FROM bursar.billing_credit_grants AS prior_grant
            JOIN bursar.credit_lots AS lot
              ON lot.source_type = 'subscription_cycle'
             AND lot.source_entry_id = prior_grant.ledger_entry_id
            WHERE prior_grant.subscription_id = p_subscription_id
              AND prior_grant.id <> v_id
              AND lot.consumed < lot.granted
            ORDER BY lot.created_at, lot.id
            FOR UPDATE OF lot
        LOOP
            PERFORM bursar.targeted_lot_debit(
                v_prior_lot.id,
                'revocation',
                v_prior_lot.amount,
                'cycle_replace:' || v_id::text
                    || ':' || v_prior_lot.id::text
            );
        END LOOP;
    END IF;

    RETURN QUERY SELECT v_result.entry_id, v_result.balance_after, FALSE, NULL::text;
END $$;

-- Reconcile a provider refund only when payment subject and currency match,
-- preserving monotonic provider state and bounded refundable amount.
CREATE FUNCTION bursar.upsert_billing_refund(
    p_provider text,
    p_provider_payment_id text,
    p_provider_refund_id text,
    p_amount_minor bigint,
    p_status text,
    p_reason text,
    p_provider_updated_at timestamptz,
    p_expected_subject_id uuid,
    p_expected_currency text,
    p_metadata jsonb
)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_pseudonymized boolean;
    v_id uuid;
    v_payment_id uuid;
    v_purpose text;
    v_grant_id uuid;
    v_source_entry uuid;
    v_credit_amount numeric;
    v_result record;
    v_currency text;
    v_subject_id uuid;
    v_environment text;
    v_existing bursar.billing_refunds;
    v_metadata jsonb;
    v_reason text;

BEGIN
    IF NOT bursar.is_nonempty_bounded_text(p_provider, 100)
       OR NOT bursar.is_nonempty_bounded_text(p_provider_payment_id, 255)
       OR NOT bursar.is_nonempty_bounded_text(p_provider_refund_id, 255)
       OR p_expected_subject_id IS NULL
       OR p_expected_currency IS NULL OR p_expected_currency !~ '^[A-Z]{3}$'
       OR NOT bursar.is_positive_safe_integer(p_amount_minor)
       OR p_status IS NULL
       OR p_status NOT IN ('pending', 'succeeded', 'failed', 'canceled')
       OR pg_catalog.isfinite(p_provider_updated_at) IS NOT TRUE
       OR NOT bursar.is_bounded_json_object(p_metadata, 16384)
       OR (
           p_reason IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_reason, 2048)
       )
    THEN
        RAISE EXCEPTION 'invalid refund state' USING ERRCODE='22023';
    END IF;

    SELECT id, provider_environment, currency, subject_id, purpose
    INTO v_payment_id, v_environment, v_currency, v_subject_id, v_purpose
    FROM bursar.billing_payments
    WHERE provider = p_provider
      AND provider_environment = bursar.current_provider_environment()
      AND provider_payment_id = p_provider_payment_id;
    IF NOT FOUND THEN
        RETURN 'refund_payment_not_found';
    END IF;

    IF p_expected_subject_id <> v_subject_id THEN
        RAISE EXCEPTION 'refund subject does not match payment' USING ERRCODE = '23514';
    END IF;
    IF p_expected_currency <> v_currency THEN
        RAISE EXCEPTION 'refund currency does not match payment' USING ERRCODE = '23514';
    END IF;

    SELECT pseudonymized_at IS NOT NULL INTO STRICT v_pseudonymized
    FROM bursar.subjects
    WHERE id = v_subject_id
    FOR UPDATE;

    -- A top-up refund may arrive before its payment event has posted.
    -- Leave no partial refund behind when the worker needs to retry.
    IF p_status = 'succeeded' AND v_purpose = 'credit_topup' THEN
        SELECT id, ledger_entry_id INTO v_grant_id, v_source_entry
        FROM bursar.billing_credit_grants
        WHERE payment_id = v_payment_id;
        IF NOT FOUND THEN
            RETURN 'refund_grant_not_found';
        END IF;
    END IF;

    v_metadata := CASE
        WHEN v_pseudonymized THEN '{}'::jsonb
        ELSE p_metadata
    END;
    v_reason := CASE WHEN v_pseudonymized THEN NULL ELSE p_reason END;

    INSERT INTO bursar.billing_refunds(
        payment_id,provider,provider_environment,provider_refund_id,
        amount_minor,currency,status,reason,metadata,provider_updated_at
    )
    VALUES (
        v_payment_id,p_provider,v_environment,p_provider_refund_id,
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
        WHERE provider = p_provider
          AND provider_environment = v_environment
          AND provider_refund_id = p_provider_refund_id;

        IF NOT FOUND
           OR ROW(
               v_existing.payment_id,
               v_existing.amount_minor,
               v_existing.currency
           ) IS DISTINCT FROM ROW(
               v_payment_id,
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

    -- The payment and refund are locked by the upsert and its bounds trigger.
    -- A stale success that lost to a newer non-success cannot debit credits.
    IF v_grant_id IS NULL OR (v_existing.id IS NOT NULL AND v_existing.status <> 'succeeded') THEN
        RETURN 'refund_recorded';
    END IF;

    SELECT credit_amount INTO v_credit_amount
    FROM bursar.billing_refund_grants
    WHERE refund_id = v_id;
    IF FOUND THEN
        RETURN CASE WHEN v_credit_amount = 0 THEN 'refund_recorded' ELSE 'refund_clawback' END;
    END IF;

    -- Keep zero-rounded allocations in the cumulative basis for the next refund.
    INSERT INTO bursar.billing_refund_grants(refund_id, grant_id, amount_minor)
    VALUES (v_id, v_grant_id, p_amount_minor)
    RETURNING credit_amount INTO v_credit_amount;
    IF v_credit_amount = 0 THEN
        RETURN 'refund_recorded';
    END IF;

    SELECT * INTO STRICT v_result FROM bursar.clawback_credit_source(
        v_source_entry, v_credit_amount, 'billing:refund:' || v_id::text,
        jsonb_build_object('refund_id', v_id, 'grant_id', v_grant_id, 'amount_minor', p_amount_minor)
    );
    IF v_result.error_code IS NOT NULL THEN
        RAISE EXCEPTION 'billing refund posting failed: %', v_result.error_code USING ERRCODE = '23514';
    END IF;
    UPDATE bursar.billing_refund_grants
    SET ledger_entry_id = v_result.entry_id
    WHERE refund_id = v_id;
    RETURN 'refund_clawback';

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
    v_pseudonymized boolean;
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
    IF NOT p_enabled THEN
        UPDATE bursar.billing_auto_recharge_profiles
        SET enabled = false,
            armed = true,
            state = 'disabled'
        WHERE subject_id = p_subject_id
          AND provider_environment = v_environment;
        RETURN true;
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

    v_pseudonymized := (bursar.lock_subject(p_subject_id)).pseudonymized_at IS NOT NULL;

    IF v_pseudonymized THEN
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
DECLARE
    v_pseudonymized boolean;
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

    v_pseudonymized := (bursar.lock_subject(p_subject_id)).pseudonymized_at IS NOT NULL;

    INSERT INTO bursar.billing_preferences(
        subject_id,auto_recharge,overage_protection,email_notifications,
        usage_alerts,invoice_reminders
    )
    VALUES (
        p_subject_id,
        p_auto_recharge AND v_pseudonymized IS NOT TRUE,
        p_overage_protection,
        p_email_notifications AND v_pseudonymized IS NOT TRUE,
        p_usage_alerts AND v_pseudonymized IS NOT TRUE,
        p_invoice_reminders AND v_pseudonymized IS NOT TRUE
    )
    ON CONFLICT (tenant_id, subject_id) DO UPDATE
    SET auto_recharge=EXCLUDED.auto_recharge,
        overage_protection=EXCLUDED.overage_protection,
        email_notifications=EXCLUDED.email_notifications,
        usage_alerts=EXCLUDED.usage_alerts,
        invoice_reminders=EXCLUDED.invoice_reminders;

    RETURN true;

END $$;

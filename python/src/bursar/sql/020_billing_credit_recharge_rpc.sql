-- Migration: 020_billing_credit_recharge_rpc.sql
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
    v_extends_previous boolean := false;
    v_new_lot uuid;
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
            SELECT t.catalog_revision_id, t.bucket_key, t.expiry_policy, t.extends_previous
            INTO v_revision, v_bucket, v_expiry_policy, v_extends_previous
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
        v_bucket, v_revision, v_expires_at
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

    SELECT id INTO v_new_lot FROM bursar.credit_lots WHERE source_entry_id = v_result.entry_id;

    IF v_new_lot IS NOT NULL AND v_extends_previous THEN
        UPDATE bursar.credit_lots AS lot
        SET expires_at = v_expires_at
        FROM bursar.credit_ledger_entries AS source
        WHERE source.id = lot.source_entry_id
          AND source.kind = 'purchase'
          AND lot.account_id = (SELECT account_id FROM bursar.credit_lots WHERE id = v_new_lot)
          AND lot.bucket_key = v_bucket
          AND lot.id <> v_new_lot
          AND lot.consumed < lot.granted
          AND lot.expires_at IS NOT NULL
          AND (v_expires_at IS NULL OR lot.expires_at < v_expires_at);
    END IF;

    IF v_cycle_renewal = 'replace_previous' THEN
        FOR v_prior_lot IN
            SELECT
                lot.id,
                lot.granted - lot.consumed AS amount
            FROM bursar.billing_credit_grants AS prior_grant
            JOIN bursar.credit_lots AS lot
              ON lot.source_entry_id = prior_grant.ledger_entry_id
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
      AND (EXCLUDED.provider_updated_at > billing_refunds.provider_updated_at
           OR (EXCLUDED.provider_updated_at = billing_refunds.provider_updated_at
               AND billing_refunds.status = 'pending'))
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

        v_id := v_existing.id;
    END IF;

    -- The subject lock serializes posting. The upsert locks the resulting refund.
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
    INSERT INTO bursar.billing_refund_grants(refund_id, grant_id)
    VALUES (v_id, v_grant_id)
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

CREATE FUNCTION bursar.enable_auto_recharge(
    p_subject_id uuid, p_provider text, p_topup_key text DEFAULT NULL,
    p_quantity integer DEFAULT NULL, p_threshold numeric DEFAULT NULL
)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_policy bursar.catalog_auto_recharge_policies;
    v_topup bursar.catalog_topups;
    v_attempt bursar.billing_auto_recharge_attempts;
    v_closed boolean := false;
    v_environment text := bursar.current_provider_environment();
BEGIN
    IF p_subject_id IS NULL OR NOT bursar.is_nonempty_bounded_text(p_provider, 100) THEN
        RAISE EXCEPTION 'invalid auto-recharge state' USING ERRCODE='22023';
    END IF;
    PERFORM pg_advisory_xact_lock_shared(hashtextextended(
        'bursar.tenant:' || bursar.require_tenant_id()::text || ':catalog.active', 0
    ));
    IF (bursar.lock_subject(p_subject_id)).pseudonymized_at IS NOT NULL THEN
        RAISE EXCEPTION 'pseudonymized subject cannot enable auto-recharge'
            USING ERRCODE = '55000';
    END IF;
    PERFORM bursar.account_for_subject(p_subject_id);
    PERFORM 1 FROM bursar.billing_auto_recharge_profiles
    WHERE subject_id = p_subject_id AND provider_environment = v_environment FOR UPDATE;
    SELECT policy.* INTO v_policy FROM bursar.catalog_auto_recharge_policies AS policy
    JOIN bursar.catalog_revisions AS revision ON revision.id = policy.catalog_revision_id
      AND revision.tenant_id = policy.tenant_id AND revision.status = 'active';
    IF NOT FOUND THEN RETURN 'not_configured'; END IF;
    p_topup_key := COALESCE(p_topup_key, v_policy.default_topup_key);
    SELECT topup.* INTO v_topup FROM bursar.catalog_topups AS topup
    JOIN bursar.catalog_provider_refs AS ref ON ref.tenant_id = topup.tenant_id
      AND ref.catalog_revision_id = topup.catalog_revision_id AND ref.object_type = 'topup'
      AND ref.object_key = topup.topup_key AND ref.provider = p_provider
      AND ref.provider_environment = v_environment
    WHERE topup.catalog_revision_id = v_policy.catalog_revision_id
      AND topup.topup_key = p_topup_key AND topup.topup_key = ANY(v_policy.eligible_topup_keys)
      AND bursar.offer_is_available(topup.availability, NULL);
    IF NOT FOUND THEN RETURN 'not_configured'; END IF;
    p_quantity := COALESCE(p_quantity, v_policy.quantity);
    p_threshold := COALESCE(p_threshold, v_policy.balance_below);
    IF p_quantity NOT BETWEEN v_policy.quantity_min AND v_policy.quantity_max
       OR NOT bursar.is_finite_numeric(p_threshold) OR NOT bursar.is_credit_numeric(p_threshold)
       OR p_threshold NOT BETWEEN v_policy.balance_min AND v_policy.balance_max
    THEN RETURN 'out_of_range'; END IF;
    SELECT * INTO v_attempt FROM bursar.billing_auto_recharge_attempts
    WHERE subject_id = p_subject_id AND provider_environment = v_environment AND state = 'action_required'
    FOR UPDATE;
    IF FOUND THEN
        PERFORM bursar.fail_auto_recharge_attempt(v_attempt, NULL, 'customer_retry', NULL);
        v_closed := true;
    END IF;
    INSERT INTO bursar.billing_auto_recharge_profiles(
        subject_id,state,provider,provider_environment,catalog_revision_id,topup_id,quantity,threshold
    ) VALUES (p_subject_id,'active',p_provider,v_environment,v_topup.catalog_revision_id,
        v_topup.id,p_quantity,p_threshold)
    ON CONFLICT (tenant_id, subject_id, provider_environment) DO UPDATE
    SET provider=EXCLUDED.provider,
        catalog_revision_id=EXCLUDED.catalog_revision_id,
        topup_id=EXCLUDED.topup_id,
        quantity=EXCLUDED.quantity,
        threshold=EXCLUDED.threshold,
        consecutive_failures=0, paused_reason=NULL, state='active',
        last_attempt_at=CASE WHEN v_closed THEN NULL ELSE billing_auto_recharge_profiles.last_attempt_at END;
    RETURN 'enabled';
END $$;

CREATE FUNCTION bursar.disable_auto_recharge(p_subject_id uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    UPDATE bursar.billing_auto_recharge_profiles SET state = 'disabled', paused_reason = NULL
    WHERE subject_id = p_subject_id AND provider_environment = bursar.current_provider_environment();
    RETURN true;
END $$;

CREATE FUNCTION bursar.pause_auto_recharge(p_subject_id uuid, p_reason text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    IF p_reason IS NULL OR p_reason NOT IN ('payment_failed', 'action_required', 'payment_method_required') THEN
        RAISE EXCEPTION 'invalid auto-recharge pause reason' USING ERRCODE = '22023';
    END IF;
    UPDATE bursar.billing_auto_recharge_profiles SET state = 'paused', paused_reason = p_reason
    WHERE subject_id = p_subject_id AND provider_environment = bursar.current_provider_environment() AND enabled;
    RETURN FOUND;
END $$;

CREATE FUNCTION bursar.resume_auto_recharge(p_subject_id uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_environment text := bursar.current_provider_environment();
    v_profile bursar.billing_auto_recharge_profiles;
    v_attempt bursar.billing_auto_recharge_attempts;
BEGIN
    PERFORM pg_advisory_xact_lock_shared(hashtextextended(
        'bursar.tenant:' || bursar.require_tenant_id()::text || ':catalog.active', 0
    ));
    PERFORM bursar.lock_subject(p_subject_id, false);
    PERFORM 1 FROM bursar.credit_accounts WHERE subject_id = p_subject_id FOR UPDATE;
    SELECT * INTO v_profile FROM bursar.billing_auto_recharge_profiles
    WHERE subject_id = p_subject_id AND provider_environment = v_environment
    FOR UPDATE;
    IF NOT FOUND OR NOT v_profile.enabled
       OR NOT EXISTS (SELECT 1 FROM bursar.auto_recharge_eligible_policy(v_profile))
    THEN
        RETURN false;
    END IF;
    SELECT * INTO v_attempt FROM bursar.billing_auto_recharge_attempts
    WHERE subject_id = p_subject_id AND provider_environment = v_environment AND state = 'action_required'
    FOR UPDATE;
    IF FOUND THEN
        PERFORM bursar.fail_auto_recharge_attempt(v_attempt, NULL, 'customer_retry', NULL);
    END IF;
    UPDATE bursar.billing_auto_recharge_profiles
    SET state = 'active', paused_reason = NULL, consecutive_failures = 0, last_attempt_at = NULL
    WHERE subject_id = p_subject_id AND provider_environment = v_environment;
    RETURN true;
END $$;

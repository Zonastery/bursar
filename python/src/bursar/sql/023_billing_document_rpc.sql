-- Migration: 023_billing_document_rpc.sql
-- Purpose: Define financial pseudonymization, invoice, dispute, and checkout RPCs.
-- Depends on: Subject identities, billing documents, payments, and checkout intents.
-- Security: SECURITY DEFINER workflows retain auditable financial state under
--   tenant/environment scope; checkout callers verify stored request digests on replay.

-- === Financial subject lifecycle ===

-- Delete application external identities and clear selected PII-bearing fields,
-- while retaining provider financial identifiers and reconciliation records.

CREATE FUNCTION bursar.pseudonymize_financial_subject(
    p_subject_id uuid
)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    PERFORM 1
    FROM bursar.subjects
    WHERE id = p_subject_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN false;
    END IF;

    DELETE FROM bursar.external_identities
    WHERE subject_id = p_subject_id;

    UPDATE bursar.billing_customers
    SET email = NULL,
        metadata = '{}'::jsonb
    WHERE subject_id = p_subject_id;

    UPDATE bursar.billing_subscriptions
    SET metadata = '{}'::jsonb
    WHERE subject_id = p_subject_id;

    UPDATE bursar.billing_payments
    SET metadata = '{}'::jsonb
    WHERE subject_id = p_subject_id;

    UPDATE bursar.billing_refunds AS refund
    SET metadata = '{}'::jsonb,
        reason = NULL
    FROM bursar.billing_payments AS payment
    WHERE payment.id = refund.payment_id
      AND payment.subject_id = p_subject_id;

    UPDATE bursar.billing_invoices
    SET metadata = '{}'::jsonb
    WHERE subject_id = p_subject_id;

    UPDATE bursar.billing_disputes
    SET metadata = '{}'::jsonb,
        reason = NULL
    WHERE subject_id = p_subject_id;

    UPDATE bursar.billing_subscription_conflicts
    SET metadata = '{}'::jsonb
    WHERE subject_id = p_subject_id;

    UPDATE bursar.billing_auto_recharge_attempts
    SET metadata = '{}'::jsonb,
        failure_message = NULL
    WHERE subject_id = p_subject_id;

    UPDATE bursar.billing_auto_recharge_profiles
    SET enabled = false,
        armed = true,
        state = 'disabled'
    WHERE subject_id = p_subject_id;

    UPDATE bursar.billing_preferences
    SET auto_recharge = false,
        email_notifications = false,
        usage_alerts = false,
        invoice_reminders = false
    WHERE subject_id = p_subject_id;

    UPDATE bursar.billing_subscription_changes AS change
    SET error_message = NULL
    FROM bursar.billing_subscriptions AS subscription
    WHERE subscription.id = change.subscription_id
      AND subscription.subject_id = p_subject_id;

    UPDATE bursar.billing_checkout_intents
    SET checkout_url = NULL, provider_customer_id = NULL
    WHERE subject_id = p_subject_id OR account_id = p_subject_id;

    UPDATE bursar.billing_event_payloads AS payload
    SET envelope = jsonb_build_object('pseudonymized', true)
    FROM bursar.billing_events AS event
    WHERE event.id = payload.event_id
      AND event.payload_received_at = payload.received_at
      AND (
          event.subject_id = p_subject_id
          OR payload.envelope->>'accountId' = p_subject_id::text
      );

    -- Received-envelope outbox rows may be the last local copy when the
    -- configured backend is external. Replace the nested envelope before any
    -- later claim can archive it. Already archived objects remain referenced
    -- for a separately confirmed external erasure workflow.
    UPDATE bursar.event_outbox AS outbox
    SET payload = jsonb_set(
        outbox.payload,
        '{envelope}',
        jsonb_build_object('pseudonymized', true),
        true
    )
    FROM bursar.billing_events AS event
    WHERE outbox.aggregate_type = 'billing_event'
      AND outbox.aggregate_id = event.id
      AND outbox.topic = 'billing.webhook_received'
      AND (
          event.subject_id = p_subject_id
          OR outbox.payload->'envelope'->>'accountId' = p_subject_id::text
      );

    UPDATE bursar.subjects
    SET pseudonymized_at = COALESCE(pseudonymized_at, now())
    WHERE id = p_subject_id;

    RETURN true;
END $$;

-- === Provider invoices and disputes ===

-- Serialize observations for an invoice even before its first invoice row exists.
-- The caller must persist a paid invoice in the same transaction before commit.
CREATE FUNCTION bursar.observe_billing_invoice_outcome(
    p_provider text,
    p_provider_invoice_id text,
    p_outcome text
)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_environment text := bursar.current_provider_environment();
BEGIN
    IF NOT bursar.is_nonempty_bounded_text(p_provider, 100)
       OR NOT bursar.is_nonempty_bounded_text(p_provider_invoice_id, 255)
       OR p_outcome IS NULL
       OR p_outcome NOT IN ('paid', 'failed')
    THEN
        RAISE EXCEPTION 'invalid invoice outcome' USING ERRCODE='22023';
    END IF;

    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
        pg_catalog.jsonb_build_array(
            'billing_invoice_outcome', bursar.require_tenant_id(),
            v_environment, p_provider, p_provider_invoice_id
        )::text,
        0
    ));

    RETURN p_outcome = 'paid' OR NOT EXISTS (
        SELECT 1
        FROM bursar.billing_invoices
        WHERE tenant_id = bursar.require_tenant_id()
          AND provider = p_provider
          AND provider_environment = v_environment
          AND provider_invoice_id = p_provider_invoice_id
          AND status = 'paid'
    );
END $$;

-- Upsert one provider invoice with immutable tenant/subject/provider identity and
-- provider-timestamp ordering across webhook replays.
CREATE FUNCTION bursar.upsert_billing_invoice(
    p_subject_id uuid,
    p_provider text,
    p_provider_invoice_id text,
    p_subscription_id uuid,
    p_status text,
    p_amount_due_minor bigint,
    p_amount_paid_minor bigint,
    p_currency text,
    p_period_start timestamptz,
    p_period_end timestamptz,
    p_metadata jsonb,
    p_provider_updated_at timestamptz
)
RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_id uuid;
    v_environment text := bursar.current_provider_environment();
    v_existing bursar.billing_invoices;
    v_metadata jsonb;
BEGIN
    IF p_subject_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_provider, 100)
       OR NOT bursar.is_nonempty_bounded_text(p_provider_invoice_id, 255)
       OR NOT bursar.is_nonempty_bounded_text(p_status, 64)
       OR NOT bursar.is_nonnegative_safe_integer(p_amount_due_minor)
       OR NOT bursar.is_nonnegative_safe_integer(p_amount_paid_minor)
       OR p_currency IS NULL
       OR p_currency !~ '^[A-Z]{3}$'
       OR (
           p_period_start IS NOT NULL
           AND p_period_end IS NOT NULL
           AND p_period_end <= p_period_start
       )
       OR NOT bursar.is_finite_timestamptz(p_provider_updated_at)
       OR (
           p_period_start IS NOT NULL
           AND NOT bursar.is_finite_timestamptz(p_period_start)
       )
       OR (
           p_period_end IS NOT NULL
           AND NOT bursar.is_finite_timestamptz(p_period_end)
       )
       OR NOT bursar.is_bounded_json_object(
           COALESCE(p_metadata, '{}'::jsonb),
           16384
       )
    THEN
        RAISE EXCEPTION 'invalid invoice state' USING ERRCODE='22023';
    END IF;

    IF p_subscription_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM bursar.billing_subscriptions
        WHERE id=p_subscription_id
          AND subject_id=p_subject_id
          AND provider=p_provider
          AND provider_environment=v_environment
    ) THEN
        RAISE EXCEPTION 'invoice subscription mismatch' USING ERRCODE='23514';

    END IF;

    INSERT INTO bursar.subjects(id)
    VALUES (p_subject_id)
    ON CONFLICT (tenant_id, id) DO NOTHING;

    PERFORM 1
    FROM bursar.subjects
    WHERE id = p_subject_id
    FOR UPDATE;

    v_metadata := CASE
        WHEN bursar.is_subject_pseudonymized(p_subject_id) THEN '{}'::jsonb
        ELSE COALESCE(p_metadata, '{}'::jsonb)
    END;

    INSERT INTO bursar.billing_invoices(
        subject_id,provider,provider_environment,provider_invoice_id,
        subscription_id,status,
        amount_due_minor,amount_paid_minor,currency,period_start,period_end,
        provider_updated_at,metadata
    )
    VALUES (
        p_subject_id,p_provider,v_environment,p_provider_invoice_id,
        p_subscription_id,p_status,
        p_amount_due_minor,p_amount_paid_minor,p_currency,p_period_start,p_period_end,
        p_provider_updated_at,v_metadata
    )
    ON CONFLICT (
        tenant_id,
        provider,
        provider_environment,
        provider_invoice_id
    ) DO UPDATE
    SET status=EXCLUDED.status,
        subscription_id=COALESCE(billing_invoices.subscription_id, EXCLUDED.subscription_id),
        amount_due_minor=EXCLUDED.amount_due_minor,
        amount_paid_minor=EXCLUDED.amount_paid_minor,
        period_start=EXCLUDED.period_start,
        period_end=EXCLUDED.period_end,
        provider_updated_at=EXCLUDED.provider_updated_at,
        metadata=EXCLUDED.metadata
    WHERE billing_invoices.subject_id=EXCLUDED.subject_id
      AND billing_invoices.currency=EXCLUDED.currency
      AND (billing_invoices.subscription_id IS NULL OR EXCLUDED.subscription_id IS NULL
           OR billing_invoices.subscription_id = EXCLUDED.subscription_id)
      AND (EXCLUDED.provider_updated_at > billing_invoices.provider_updated_at
           OR (EXCLUDED.provider_updated_at = billing_invoices.provider_updated_at
               AND billing_invoices.subscription_id IS NULL
               AND EXCLUDED.subscription_id IS NOT NULL
               AND ROW(billing_invoices.status, billing_invoices.amount_due_minor,
                       billing_invoices.amount_paid_minor, billing_invoices.period_start,
                       billing_invoices.period_end, billing_invoices.metadata)
                   IS NOT DISTINCT FROM
                   ROW(EXCLUDED.status, EXCLUDED.amount_due_minor, EXCLUDED.amount_paid_minor,
                       EXCLUDED.period_start, EXCLUDED.period_end, EXCLUDED.metadata)))
    RETURNING id INTO v_id;

    IF v_id IS NULL THEN
        SELECT *
        INTO v_existing
        FROM bursar.billing_invoices
        WHERE provider = p_provider
          AND provider_environment = v_environment
          AND provider_invoice_id = p_provider_invoice_id;

        IF NOT FOUND
           OR ROW(
               v_existing.subject_id,
               CASE WHEN v_existing.subscription_id IS NOT NULL AND p_subscription_id IS NOT NULL
                    THEN v_existing.subscription_id END,
               v_existing.currency
           ) IS DISTINCT FROM ROW(
               p_subject_id,
               CASE WHEN v_existing.subscription_id IS NOT NULL AND p_subscription_id IS NOT NULL
                    THEN p_subscription_id END,
               p_currency
           )
        THEN
            RAISE EXCEPTION 'invoice identity conflict' USING ERRCODE='23505';
        END IF;

        IF v_existing.provider_updated_at = p_provider_updated_at
           AND ROW(
               v_existing.status,
               v_existing.amount_due_minor,
               v_existing.amount_paid_minor,
               v_existing.period_start,
               v_existing.period_end,
               v_existing.metadata
           ) IS DISTINCT FROM ROW(
               p_status,
               p_amount_due_minor,
               p_amount_paid_minor,
               p_period_start,
               p_period_end,
               v_metadata
           )
        THEN
            RAISE EXCEPTION
                'conflicting invoice state at provider timestamp'
                USING ERRCODE='23514';
        END IF;

        v_id := v_existing.id;
    END IF;

    RETURN v_id;

END $$;

-- Upsert one provider dispute only for a payment in the same tenant/environment,
-- rejecting stale provider updates and cross-payment reassignment.
CREATE FUNCTION bursar.upsert_billing_dispute(
    p_provider text,
    p_provider_dispute_id text,
    p_payment_id uuid,
    p_status text,
    p_reason text,
    p_metadata jsonb,
    p_provider_updated_at timestamptz
)
RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_id uuid;
    v_subject uuid;
    v_environment text := bursar.current_provider_environment();
    v_existing bursar.billing_disputes;
    v_metadata jsonb;
    v_reason text;
BEGIN
    IF NOT bursar.is_nonempty_bounded_text(p_provider, 100)
       OR NOT bursar.is_nonempty_bounded_text(p_provider_dispute_id, 255)
       OR p_payment_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_status, 64)
       OR NOT bursar.is_finite_timestamptz(p_provider_updated_at)
       OR NOT bursar.is_bounded_json_object(
           COALESCE(p_metadata, '{}'::jsonb),
           16384
       )
       OR (
           p_reason IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_reason, 2048)
       )
    THEN
        RAISE EXCEPTION 'invalid dispute state' USING ERRCODE='22023';
    END IF;

    SELECT subject_id INTO v_subject
    FROM bursar.billing_payments
    WHERE id=p_payment_id
      AND provider=p_provider
      AND provider_environment=v_environment;

    IF NOT FOUND THEN RAISE EXCEPTION 'dispute payment missing' USING ERRCODE='23503';
 END IF;

    PERFORM 1
    FROM bursar.subjects
    WHERE id = v_subject
    FOR UPDATE;

    v_metadata := CASE
        WHEN bursar.is_subject_pseudonymized(v_subject) THEN '{}'::jsonb
        ELSE COALESCE(p_metadata, '{}'::jsonb)
    END;
    v_reason := CASE
        WHEN bursar.is_subject_pseudonymized(v_subject) THEN NULL
        ELSE p_reason
    END;

    INSERT INTO bursar.billing_disputes(
        subject_id,provider,provider_environment,provider_dispute_id,
        payment_id,status,reason,provider_updated_at,metadata
    )
    VALUES (
        v_subject,p_provider,v_environment,p_provider_dispute_id,
        p_payment_id,p_status,v_reason,p_provider_updated_at,
        v_metadata
    )
    ON CONFLICT (
        tenant_id,
        provider,
        provider_environment,
        provider_dispute_id
    ) DO UPDATE
    SET status=EXCLUDED.status,
        reason=EXCLUDED.reason,
        provider_updated_at=EXCLUDED.provider_updated_at,
        metadata=EXCLUDED.metadata
    WHERE billing_disputes.payment_id=EXCLUDED.payment_id
      AND EXCLUDED.provider_updated_at > billing_disputes.provider_updated_at
    RETURNING id INTO v_id;

    IF v_id IS NULL THEN
        SELECT *
        INTO v_existing
        FROM bursar.billing_disputes
        WHERE provider = p_provider
          AND provider_environment = v_environment
          AND provider_dispute_id = p_provider_dispute_id;

        IF NOT FOUND OR v_existing.payment_id <> p_payment_id THEN
            RAISE EXCEPTION 'dispute identity conflict' USING ERRCODE='23505';
        END IF;

        IF v_existing.provider_updated_at = p_provider_updated_at
           AND ROW(
               v_existing.status,
               v_existing.reason,
               v_existing.metadata
           ) IS DISTINCT FROM ROW(
               p_status,
               v_reason,
               v_metadata
           )
        THEN
            RAISE EXCEPTION
                'conflicting dispute state at provider timestamp'
                USING ERRCODE='23514';
        END IF;

        v_id := v_existing.id;
    END IF;

    RETURN v_id;

END $$;

-- === Checkout intent lifecycle ===

-- Create or return a checkout request keyed by tenant, subject, environment,
-- and operation key; callers compare its digest before provider side effects.
CREATE FUNCTION bursar.create_checkout_intent(
    p_subject_id uuid,
    p_provider text,
    p_operation_key text,
    p_checkout_kind text,
    p_product_key text,
    p_request_digest bytea,
    p_expires_at timestamptz,
    p_provider_session_id text DEFAULT NULL,
    p_checkout_url text DEFAULT NULL,
    p_region text DEFAULT NULL,
    p_expected_revision uuid DEFAULT NULL,
    p_account_id uuid DEFAULT NULL,
    p_provider_customer_id text DEFAULT NULL
)
RETURNS uuid
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_id uuid;
    v_revision uuid;
    v_winner_revision uuid;
    v_environment text := bursar.current_provider_environment();
    v_availability jsonb;
    v_object_type text;
BEGIN
    IF p_subject_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_provider, 100)
       OR NOT bursar.is_nonempty_bounded_text(p_operation_key, 255)
       OR p_checkout_kind IS NULL
       OR p_checkout_kind NOT IN ('subscription', 'credit_topup')
       OR NOT bursar.is_nonempty_bounded_text(p_product_key, 255)
       OR p_request_digest IS NULL
       OR octet_length(p_request_digest) <> 32
       OR NOT bursar.is_finite_timestamptz(p_expires_at)
       OR p_expires_at <= now()
       OR (
           p_provider_session_id IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(
               p_provider_session_id,
               255
           )
       )
       OR (
           p_checkout_url IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_checkout_url, 8192)
       )
       OR (p_provider_customer_id IS NOT NULL AND NOT bursar.is_nonempty_bounded_text(p_provider_customer_id, 255))
       OR (
           p_region IS NOT NULL
           AND upper(btrim(p_region)) !~ '^[A-Z]{2}(-[A-Z0-9]{1,3})?$'
       )
    THEN
        RAISE EXCEPTION 'invalid checkout intent'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO bursar.subjects(id)
    SELECT id FROM (SELECT DISTINCT unnest(ARRAY[p_subject_id, COALESCE(p_account_id, p_subject_id)]) AS id) AS subjects
    ORDER BY id
    ON CONFLICT (tenant_id, id) DO NOTHING;

    PERFORM 1
    FROM bursar.subjects
    WHERE id IN (p_subject_id, COALESCE(p_account_id, p_subject_id))
    ORDER BY id
    FOR UPDATE;

    IF bursar.is_subject_pseudonymized(p_subject_id)
       OR bursar.is_subject_pseudonymized(COALESCE(p_account_id, p_subject_id)) THEN
        RAISE EXCEPTION 'pseudonymized subject cannot create checkout'
            USING ERRCODE = '55000';
    END IF;

    -- Return the immutable winner before consulting today's catalog. The
    -- caller compares its stored digest before any provider side effect.
    SELECT id, catalog_revision_id INTO v_id, v_winner_revision FROM bursar.billing_checkout_intents
    WHERE subject_id = p_subject_id
      AND provider_environment = v_environment AND operation_key = p_operation_key;
    IF FOUND THEN
        IF p_expected_revision IS NOT NULL AND v_winner_revision <> p_expected_revision THEN
            RAISE EXCEPTION 'checkout catalog changed' USING ERRCODE = '40001';
        END IF;
        RETURN v_id;
    END IF;

    SELECT id
    INTO v_revision
    FROM bursar.catalog_revisions
    WHERE status = 'active'
    FOR SHARE;

    IF v_revision IS NULL THEN
        RAISE EXCEPTION 'active catalog missing'
            USING ERRCODE = '23503';
    END IF;

    IF p_expected_revision IS NOT NULL AND p_expected_revision <> v_revision THEN
        RAISE EXCEPTION 'checkout catalog changed' USING ERRCODE = '40001';
    END IF;

    v_object_type := CASE p_checkout_kind
        WHEN 'subscription' THEN 'offer'
        ELSE 'topup'
    END;

    IF p_checkout_kind = 'subscription' THEN
        SELECT offer.availability
        INTO v_availability
        FROM bursar.catalog_offers AS offer
        WHERE offer.catalog_revision_id = v_revision
          AND offer.offer_key = p_product_key;
    ELSE
        SELECT topup.availability
        INTO v_availability
        FROM bursar.catalog_topups AS topup
        WHERE topup.catalog_revision_id = v_revision
          AND topup.topup_key = p_product_key;
    END IF;

    IF NOT FOUND
       OR NOT EXISTS (
           SELECT 1
           FROM bursar.catalog_provider_refs AS reference
           WHERE reference.catalog_revision_id = v_revision
             AND reference.provider = p_provider
             AND reference.provider_environment = v_environment
             AND reference.object_type = v_object_type
             AND reference.object_key = p_product_key
       )
    THEN
        RAISE EXCEPTION 'checkout product is not available from provider'
            USING ERRCODE = '22023';
    END IF;

    IF NOT bursar.offer_is_available(v_availability, p_region)
    THEN
        RAISE EXCEPTION 'checkout product is outside its availability'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO bursar.billing_checkout_intents AS intent(
        subject_id,
        account_id,
        provider,
        provider_environment,
        operation_key,
        checkout_kind,
        product_key,
        region,
        catalog_revision_id,
        request_digest,
        expires_at,
        provider_session_id,
        checkout_url,
        provider_customer_id
    )
    VALUES (
        p_subject_id,
        COALESCE(p_account_id, p_subject_id),
        p_provider,
        v_environment,
        p_operation_key,
        p_checkout_kind,
        p_product_key,
        upper(btrim(p_region)),
        v_revision,
        p_request_digest,
        p_expires_at,
        p_provider_session_id,
        p_checkout_url,
        p_provider_customer_id
    )
    ON CONFLICT (
        tenant_id,
        subject_id,
        provider_environment,
        operation_key
    )
    DO NOTHING
    RETURNING id INTO v_id;

    IF v_id IS NULL THEN
        -- A replay returns the immutable winner regardless of whether the new
        -- request matches it. Commerce callers compare the returned stored
        -- digest before any provider side effect and map a mismatch to their
        -- stable checkout-conflict error. Raising a generic uniqueness error
        -- here would bypass that domain contract.
        SELECT existing.id, existing.catalog_revision_id
        INTO v_id, v_winner_revision
        FROM bursar.billing_checkout_intents AS existing
        WHERE existing.subject_id = p_subject_id
          AND existing.provider_environment = v_environment
          AND existing.operation_key = p_operation_key;

        IF NOT FOUND THEN
            -- ON CONFLICT waits for an in-flight winner. A missing row after
            -- that fence indicates invariant corruption, not a caller-level
            -- idempotency conflict.
            RAISE EXCEPTION 'checkout intent replay row is missing'
                USING ERRCODE = '55000';
        END IF;
        IF p_expected_revision IS NOT NULL AND v_winner_revision <> p_expected_revision THEN
            RAISE EXCEPTION 'checkout catalog changed' USING ERRCODE = '40001';
        END IF;
    END IF;

    RETURN v_id;
END
$$;

-- Attach provider session data or advance status without reopening terminal intents.
CREATE FUNCTION bursar.advance_checkout_intent(
    p_intent_id uuid,
    p_status text DEFAULT NULL,
    p_provider_session_id text DEFAULT NULL,
    p_checkout_url text DEFAULT NULL,
    p_expected_provider text DEFAULT NULL,
    p_expected_account_id uuid DEFAULT NULL
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_intent bursar.billing_checkout_intents;
BEGIN
    IF (
           p_status IS NOT NULL
           AND p_status NOT IN ('open', 'completed', 'failed', 'expired')
       )
       OR (
           p_provider_session_id IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(
               p_provider_session_id,
               255
           )
       )
       OR (
           p_checkout_url IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_checkout_url, 8192)
       )
    THEN
        RETURN false;
    END IF;

    SELECT *
    INTO v_intent
    FROM bursar.billing_checkout_intents
    WHERE id = p_intent_id
      AND provider_environment = bursar.current_provider_environment()
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN false;
    END IF;

    IF (p_expected_provider IS NULL) <> (p_expected_account_id IS NULL)
       OR (p_expected_provider IS NOT NULL AND (
           v_intent.provider <> p_expected_provider
           OR v_intent.account_id <> p_expected_account_id
       ))
    THEN
        RETURN false;
    END IF;

    -- A provider may settle after a failed payment or local intent expiry.
    -- Verified completion is authoritative over either earlier state.
    IF v_intent.status <> 'open'
       AND NOT (
           v_intent.status IN ('failed', 'expired')
           AND p_status IS NOT DISTINCT FROM 'completed'
           AND p_provider_session_id IS NULL
           AND p_checkout_url IS NULL
       )
       AND (
           p_status IS NULL
           OR p_status <> v_intent.status
           OR p_provider_session_id IS NOT NULL
           OR p_checkout_url IS NOT NULL
       )
    THEN
        RETURN false;
    END IF;

    IF p_provider_session_id IS NOT NULL
       AND v_intent.provider_session_id IS NOT NULL
       AND v_intent.provider_session_id <> p_provider_session_id
    THEN
        RETURN false;
    END IF;

    UPDATE bursar.billing_checkout_intents
    SET status = COALESCE(p_status, status),
        provider_session_id = COALESCE(
            CASE
                WHEN bursar.is_subject_pseudonymized(v_intent.subject_id)
                  OR bursar.is_subject_pseudonymized(v_intent.account_id) THEN NULL
                ELSE p_provider_session_id
            END,
            provider_session_id
        ),
        checkout_url = CASE
            WHEN bursar.is_subject_pseudonymized(v_intent.subject_id)
                  OR bursar.is_subject_pseudonymized(v_intent.account_id) THEN NULL
            ELSE COALESCE(p_checkout_url, checkout_url)
        END,
        updated_at = now()
    WHERE id = p_intent_id;

    RETURN true;
END
$$;

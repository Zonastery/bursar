-- Migration: 017_billing_lifecycle_rpc.sql
-- Purpose: Define provider-event leasing and entitlement conflict RPCs.
-- Depends on: Billing events, subscriptions, and provider identities.
-- Security: SECURITY DEFINER workflows bind provider records to the current tenant
--   and provider environment, fencing retries with claim tokens and idempotency keys.

-- === Provider event lease lifecycle ===

-- Claim or replay one provider event by tenant, environment, provider, and event ID.
CREATE FUNCTION bursar.claim_billing_event(
    p_provider text,
    p_event_id text,
    p_event_type text,
    p_envelope jsonb DEFAULT '{}'::jsonb,
    p_lease_seconds integer DEFAULT 300
)
RETURNS TABLE (
    result text,
    event_id uuid,
    claim_token uuid
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_event bursar.billing_events;
    v_token uuid := gen_random_uuid();
    v_environment text := bursar.current_provider_environment();
    v_envelope jsonb := COALESCE(p_envelope, '{}'::jsonb);
    v_received_at timestamptz := now();
    v_resolved_topup_id uuid;
BEGIN
    IF NOT bursar.is_nonempty_bounded_text(p_provider, 100)
       OR NOT bursar.is_nonempty_bounded_text(p_event_id, 255)
       OR NOT bursar.is_nonempty_bounded_text(p_event_type, 255)
       OR p_lease_seconds IS NULL
       OR p_lease_seconds < 1 OR p_lease_seconds > 3600
       OR NOT bursar.is_bounded_json_object(v_envelope, 1048576)
    THEN
        RETURN QUERY SELECT 'invalid_request', NULL::uuid, NULL::uuid;
        RETURN;
    END IF;

    -- Serialize claims for one event before its row exists, so a concurrent
    -- delivery waits for the insert instead of racing it.
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
        pg_catalog.jsonb_build_array(
            'billing_event_claim', bursar.require_tenant_id(), v_environment, p_provider, p_event_id
        )::text,
        0
    ));
    SELECT * INTO v_event
    FROM bursar.billing_events
    WHERE tenant_id = bursar.require_tenant_id()
      AND provider = p_provider
      AND provider_environment = v_environment
      AND provider_event_id = p_event_id
    FOR UPDATE;

    IF v_event.status = 'completed' THEN
        RETURN QUERY SELECT 'duplicate', v_event.id, NULL::uuid;
        RETURN;
    END IF;

    IF v_event.status = 'processing' AND v_event.claim_expires_at > clock_timestamp() THEN
        -- Do not acknowledge an in-flight delivery as completed. If the active
        -- worker dies after this request returns, a provider that received a
        -- successful duplicate response may never retry the event.
        RETURN QUERY SELECT 'busy', v_event.id, NULL::uuid;
        RETURN;
    END IF;

    -- Pin provider-only purchase terms with the durable event claim. If the
    -- mapping does not exist yet, a later retry may resolve it after repair.
    IF p_event_type = 'payment.succeeded'
       AND v_envelope #>> '{payment,purpose}' = 'credit_topup'
       AND v_envelope #>> '{metadata,checkout_intent_id}' IS NULL
       AND v_envelope #>> '{metadata,auto_recharge_attempt_id}' IS NULL
       AND bursar.is_nonempty_bounded_text(
           v_envelope #>> '{payment,providerPaymentId}', 255
       )
    THEN
        -- Different event IDs may describe the same payment. Serialize their
        -- claims and reuse the first successful pin for that payment.
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
            pg_catalog.jsonb_build_array(
                'billing_topup_claim', bursar.require_tenant_id(), v_environment,
                p_provider, v_envelope #>> '{payment,providerPaymentId}'
            )::text,
            0
        ));

        SELECT event.resolved_topup_id INTO v_resolved_topup_id
        FROM bursar.billing_events AS event
        WHERE event.tenant_id = bursar.require_tenant_id()
          AND event.provider = p_provider
          AND event.provider_environment = v_environment
          AND event.event_type = 'payment.succeeded'
          AND event.settlement_reference = 'payment:' ||
              (v_envelope #>> '{payment,providerPaymentId}')
          AND event.resolved_topup_id IS NOT NULL
        ORDER BY event.created_at, event.id
        LIMIT 1;

        IF v_resolved_topup_id IS NULL THEN
            SELECT topup.id INTO v_resolved_topup_id
            FROM bursar.resolve_catalog_topup(
                p_provider,
                CASE
                    WHEN v_envelope #>> '{payment,refs,priceId}' IS NOT NULL THEN 'price_id'
                    WHEN v_envelope #>> '{payment,refs,productId}' IS NOT NULL THEN 'product_id'
                    ELSE 'one_time'
                END,
                COALESCE(
                    v_envelope #>> '{payment,refs,priceId}',
                    v_envelope #>> '{payment,refs,productId}',
                    v_envelope #>> '{payment,refs,lookupKey}'
                )
            ) AS topup;
        END IF;
    END IF;

    IF v_event.id IS NOT NULL THEN
        UPDATE bursar.billing_events
        SET status = 'processing',
            resolved_topup_id = COALESCE(resolved_topup_id, v_resolved_topup_id),
            attempt_count = attempt_count + 1,
            claim_token = v_token,
            claim_expires_at = clock_timestamp() + make_interval(secs => p_lease_seconds)
        WHERE id = v_event.id;
        RETURN QUERY SELECT 'claimed', v_event.id, v_token;
        RETURN;
    END IF;

    INSERT INTO bursar.billing_events(
        provider,provider_environment,provider_event_id,event_type,cycle_reference,
        settlement_reference,resolved_topup_id,
        payload_received_at,status,claim_token,claim_expires_at
    )
    VALUES (
        p_provider,v_environment,p_event_id,p_event_type,
        CASE
            WHEN v_envelope #> '{subscription,cyclePayment}' IS NOT NULL
                AND v_envelope #> '{subscription,cyclePayment}' <> 'true'::jsonb THEN NULL
            WHEN p_event_type = 'invoice.paid' AND p_provider <> 'dodo'
                THEN 'invoice:' || (v_envelope #>> '{invoice,providerInvoiceId}')
            WHEN p_event_type = 'payment.succeeded' AND p_provider <> 'stripe'
                AND v_envelope #>> '{payment,purpose}' = 'subscription'
                THEN 'payment:' || (v_envelope #>> '{payment,providerPaymentId}')
            WHEN p_event_type = 'subscription.renewed' AND p_provider NOT IN ('stripe', 'dodo')
                THEN 'event:' || p_event_id
        END,
        CASE
            WHEN p_event_type IN ('invoice.paid', 'invoice.payment_failed', 'payment.failed')
                 AND v_envelope #>> '{invoice,providerInvoiceId}' IS NOT NULL
                THEN 'invoice:' || (v_envelope #>> '{invoice,providerInvoiceId}')
            WHEN p_event_type IN ('payment.succeeded', 'payment.failed')
                THEN 'payment:' || (v_envelope #>> '{payment,providerPaymentId}')
        END,
        v_resolved_topup_id,v_received_at,
        'processing',v_token,clock_timestamp()+make_interval(secs=>p_lease_seconds)
    )
    RETURNING * INTO v_event;

    IF bursar.current_billing_payload_backend() = 'postgres' THEN
        INSERT INTO bursar.billing_event_payloads(event_id, received_at, envelope)
        VALUES (v_event.id, v_received_at, v_envelope);
    ELSE
        INSERT INTO bursar.event_outbox(
            topic,
            aggregate_type,
            aggregate_id,
            idempotency_key,
            payload
        )
        VALUES(
            'billing.webhook_received',
            'billing_event',
            v_event.id,
            'billing-event-received:' || v_event.id::text,
            jsonb_build_object(
                'delivery_required', true,
                'tenant_id', v_event.tenant_id,
                'event_id', v_event.id,
                'provider', v_event.provider,
                'provider_environment', v_event.provider_environment,
                'provider_event_id', v_event.provider_event_id,
                'event_type', v_event.event_type,
                'status', v_event.status,
                'received_at', v_event.payload_received_at,
                'completed_at', v_event.completed_at,
                'envelope', v_envelope
            )
        );
    END IF;

    RETURN QUERY SELECT 'claimed', v_event.id, v_token;
END $$;

-- Both outcomes require the same live lease. A failed attempt can lack a diagnostic.
CREATE FUNCTION bursar.finish_billing_event(
    p_provider text,
    p_event_id text,
    p_claim_token uuid,
    p_status bursar.billing_event_status,
    p_error text DEFAULT NULL
)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    IF p_status IS NULL OR p_status NOT IN ('completed', 'failed')
       OR p_claim_token IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_provider, 100)
       OR NOT bursar.is_nonempty_bounded_text(p_event_id, 255)
       OR (p_error IS NOT NULL AND (
           p_status <> 'failed' OR NOT bursar.is_nonempty_bounded_text(p_error, 8192)
       ))
    THEN
        RETURN false;
    END IF;

    UPDATE bursar.billing_events
    SET status = p_status,
        claim_token = NULL,
        claim_expires_at = NULL,
        completed_at = CASE WHEN p_status = 'completed' THEN clock_timestamp() END,
        last_error = CASE WHEN p_status = 'failed' THEN p_error ELSE last_error END
    WHERE tenant_id = bursar.require_tenant_id()
      AND provider = p_provider
      AND provider_environment = bursar.current_provider_environment()
      AND provider_event_id = p_event_id
      AND status = 'processing'
      AND claim_token = p_claim_token
      AND claim_expires_at > clock_timestamp();

    RETURN FOUND;
END
$$;

-- Bind a received provider event to the subject it causally affected. Lock the
-- subject before the event so attribution and one-time pseudonymization cannot
-- pass each other and leave a late-attributed envelope containing subject data.
-- This helper is intentionally not granted to application roles.
CREATE FUNCTION bursar.attribute_billing_event_subject(
    p_event_id uuid,
    p_subject_id uuid
)
RETURNS boolean
LANGUAGE plpgsql SET search_path TO '' AS $$
DECLARE
    v_pseudonymized boolean;
    v_subject_id uuid;
    v_received_at timestamptz;
BEGIN
    IF p_event_id IS NULL OR p_subject_id IS NULL THEN
        RETURN false;
    END IF;

    SELECT subject.pseudonymized_at IS NOT NULL
    INTO v_pseudonymized
    FROM bursar.subjects AS subject
    WHERE subject.id = p_subject_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN false;
    END IF;

    SELECT event.subject_id, event.payload_received_at
    INTO v_subject_id, v_received_at
    FROM bursar.billing_events AS event
    WHERE event.id = p_event_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN false;
    ELSIF v_subject_id IS NULL THEN
        UPDATE bursar.billing_events
        SET subject_id = p_subject_id
        WHERE id = p_event_id;
    ELSIF v_subject_id <> p_subject_id THEN
        RAISE EXCEPTION 'billing event subject conflict'
            USING ERRCODE = '23505';
    END IF;

    IF v_pseudonymized THEN
        UPDATE bursar.billing_event_payloads AS payload
        SET envelope = jsonb_build_object('pseudonymized', true)
        WHERE payload.event_id = p_event_id
          AND payload.received_at = v_received_at;

        UPDATE bursar.event_outbox AS outbox
        SET payload = jsonb_set(
            outbox.payload,
            '{envelope}',
            jsonb_build_object('pseudonymized', true),
            true
        )
        WHERE outbox.aggregate_type = 'billing_event'
          AND outbox.aggregate_id = p_event_id
          AND outbox.topic = 'billing.webhook_received';
    END IF;

    RETURN true;
END
$$;

-- === Entitlement conflict resolution ===

-- Idempotently record a duplicate current-subscription conflict without mutating
-- either provider subscription into a state that was not observed.
CREATE FUNCTION bursar.record_subscription_conflict(
    p_subject_id uuid,
    p_provider text,
    p_duplicate_provider_subscription_id text,
    p_existing_provider_subscription_id text DEFAULT NULL,
    p_provider_event_id text DEFAULT NULL,
    p_metadata jsonb DEFAULT '{}'::jsonb
)
RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_id bigint;
    v_existing_subscription_id uuid;
    v_billing_event_id uuid;
    v_environment text := bursar.current_provider_environment();
    v_existing bursar.billing_subscription_conflicts;
    v_subject_pseudonymized boolean := false;
    v_metadata jsonb;
BEGIN
    IF NOT bursar.is_nonempty_bounded_text(p_provider, 100)
       OR NOT bursar.is_nonempty_bounded_text(
           p_duplicate_provider_subscription_id,
           255
       )
       OR (
           p_existing_provider_subscription_id IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(
               p_existing_provider_subscription_id,
               255
           )
       )
       OR (
           p_provider_event_id IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(
               p_provider_event_id,
               255
           )
       )
       OR NOT bursar.is_bounded_json_object(p_metadata, 16384)
    THEN
        RAISE EXCEPTION 'invalid subscription conflict'
            USING ERRCODE = '22023';
    END IF;

    IF p_subject_id IS NOT NULL THEN
        SELECT subject.pseudonymized_at IS NOT NULL
        INTO v_subject_pseudonymized
        FROM bursar.subjects AS subject
        WHERE subject.id = p_subject_id
        FOR UPDATE;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'conflict subject missing'
                USING ERRCODE = '23503';
        END IF;
    END IF;

    v_metadata := CASE
        WHEN v_subject_pseudonymized THEN '{}'::jsonb
        ELSE p_metadata
    END;

    IF p_existing_provider_subscription_id IS NOT NULL THEN
        SELECT subscription.id
        INTO v_existing_subscription_id
        FROM bursar.billing_subscriptions AS subscription
        WHERE subscription.provider = p_provider
          AND subscription.provider_environment = v_environment
          AND subscription.provider_subscription_id =
              p_existing_provider_subscription_id
          AND (
              p_subject_id IS NULL
              OR subscription.subject_id = p_subject_id
          );

        IF NOT FOUND THEN
            RAISE EXCEPTION 'existing subscription missing for conflict'
                USING ERRCODE = '23503';
        END IF;
    END IF;

    IF p_provider_event_id IS NOT NULL THEN
        SELECT event.id
        INTO v_billing_event_id
        FROM bursar.billing_events AS event
        WHERE event.provider = p_provider
          AND event.provider_environment = v_environment
          AND event.provider_event_id = p_provider_event_id;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'billing event missing for conflict'
                USING ERRCODE = '23503';
        END IF;

        IF p_subject_id IS NOT NULL
           AND NOT bursar.attribute_billing_event_subject(
               v_billing_event_id,
               p_subject_id
           )
        THEN
            RAISE EXCEPTION 'billing event missing for conflict'
                USING ERRCODE = '23503';
        END IF;
    END IF;

    INSERT INTO bursar.billing_subscription_conflicts(
        subject_id,
        provider,
        provider_environment,
        duplicate_provider_subscription_id,
        existing_subscription_id,
        billing_event_id,
        metadata
    )
    VALUES (
        p_subject_id,
        p_provider,
        v_environment,
        p_duplicate_provider_subscription_id,
        v_existing_subscription_id,
        v_billing_event_id,
        v_metadata
    )
    ON CONFLICT (
        tenant_id,
        provider,
        provider_environment,
        duplicate_provider_subscription_id
    ) DO NOTHING
    RETURNING id INTO v_id;

    IF v_id IS NULL THEN
        SELECT *
        INTO v_existing
        FROM bursar.billing_subscription_conflicts AS conflict
        WHERE conflict.provider = p_provider
          AND conflict.provider_environment = v_environment
          AND conflict.duplicate_provider_subscription_id =
              p_duplicate_provider_subscription_id;

        IF NOT FOUND
           OR ROW(
               v_existing.subject_id,
               v_existing.existing_subscription_id,
               v_existing.billing_event_id,
               v_existing.metadata
           ) IS DISTINCT FROM ROW(
               p_subject_id,
               v_existing_subscription_id,
               v_billing_event_id,
               v_metadata
           )
        THEN
            RAISE EXCEPTION 'subscription conflict identity mismatch'
                USING ERRCODE = '23505';
        END IF;

        v_id := v_existing.id;
    END IF;

    RETURN v_id;
END $$;

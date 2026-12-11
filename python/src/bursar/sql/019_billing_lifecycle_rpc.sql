-- Migration: 019_billing_lifecycle_rpc.sql
-- Purpose: Define provider-event leasing, entitlement conflict, credit, and refund RPCs.
-- Depends on: Billing events, subscriptions, grants, refunds, and credit ledger RPCs.
-- Security: SECURITY DEFINER workflows bind provider records to the current tenant
--   and provider environment, fencing retries with claim tokens and idempotency keys.

-- === Provider event lease lifecycle ===

-- Claim or replay one provider event by tenant, environment, provider, event ID,
-- and immutable envelope digest; expired claims may be safely reacquired.

-- Normalize only typed billing timestamps; opaque metadata and all other
-- envelope fields remain byte-for-byte equivalent JSON values.
CREATE FUNCTION bursar.canonical_billing_event_envelope(p_envelope jsonb)
RETURNS jsonb LANGUAGE plpgsql STABLE SET search_path TO '' AS $$
DECLARE
    v_envelope jsonb := p_envelope;
    v_path text[];
    v_text text;
BEGIN
    FOR v_path IN
        SELECT ARRAY['invoice', 'periodStart'] UNION ALL
        SELECT ARRAY['invoice', 'periodEnd'] UNION ALL
        SELECT ARRAY['subscription', 'periodStart'] UNION ALL
        SELECT ARRAY['subscription', 'periodEnd'] UNION ALL
        SELECT ARRAY['subscription', 'trialEnd'] UNION ALL
        SELECT ARRAY['subscription', 'cancelAt'] UNION ALL
        SELECT ARRAY['subscription', 'endedAt']
    LOOP
        IF jsonb_typeof(v_envelope #> v_path) = 'string' THEN
            v_text := v_envelope #>> v_path;
            IF v_text ~ '^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})$' THEN
                BEGIN
                    v_envelope := jsonb_set(v_envelope, v_path, to_jsonb(
                        to_char(v_text::timestamptz AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')
                    ));
                EXCEPTION WHEN datetime_field_overflow OR invalid_datetime_format THEN
                    NULL;
                END;
            END IF;
        END IF;
    END LOOP;
    RETURN v_envelope;
END;
$$;

-- Generated Dodo identities are versioned by the SDK; trusted identities retain
-- the exact source instant, while older versions may have lost precision.
-- IDs outside this strict shape are not
-- eligible for aliasing.
CREATE FUNCTION bursar.dodo_precise_identity(p_id text)
RETURNS text LANGUAGE plpgsql STABLE SET search_path TO '' AS $$
DECLARE v_parts text[]; v_instant timestamptz; v_fraction text;
BEGIN
    v_parts := regexp_match(p_id, '^dodo:((payment|subscription|refund|dispute)\.[a-z_]+):(.+):([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]+)?(Z|[+]00:00))$');
    IF v_parts IS NULL OR v_parts[1] NOT IN (
        'subscription.active','subscription.renewed','subscription.cancelled','subscription.expired',
        'subscription.failed','subscription.on_hold','subscription.paused','subscription.updated',
        'subscription.plan_changed','payment.succeeded','payment.failed','payment.cancelled',
        'refund.succeeded','refund.failed','dispute.opened','dispute.won','dispute.lost',
        'dispute.accepted','dispute.cancelled','dispute.challenged','dispute.expired'
    ) THEN RETURN NULL; END IF;
    BEGIN v_instant := (left(v_parts[4], 19) || 'Z')::timestamptz;
    EXCEPTION WHEN datetime_field_overflow OR invalid_datetime_format THEN RETURN NULL;
    END;
    v_fraction := rtrim(COALESCE(substr(v_parts[5], 2), ''), '0');
    IF length(v_fraction) > 6 THEN
        RETURN 'dodo:' || v_parts[1] || ':' || v_parts[3] || ':' ||
            to_char(v_instant AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS') || '.' || v_fraction || 'Z';
    END IF;
    v_instant := v_parts[4]::timestamptz;
    RETURN 'dodo:' || v_parts[1] || ':' || v_parts[3] || ':' ||
        to_char(v_instant AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"');
END;
$$;

CREATE FUNCTION bursar.dodo_identity_bucket(p_identity text, p_digits integer)
RETURNS text LANGUAGE sql IMMUTABLE SET search_path TO '' AS $$
    SELECT CASE WHEN p_identity IS NULL THEN NULL ELSE
        left(p_identity, length(p_identity) - length(substring(p_identity FROM '([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[.][0-9]+Z)$')))
        || left(substring(p_identity FROM '([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[.][0-9]+Z)$'), 20 + p_digits)
    END
$$;

CREATE FUNCTION bursar.claim_billing_event(
    p_provider text,
    p_event_id text,
    p_event_type text,
    p_envelope jsonb DEFAULT '{}'::jsonb,
    p_lease_seconds integer DEFAULT 300,
    p_attempt_limit integer DEFAULT 3
)
RETURNS TABLE (
    result text,
    event_id uuid,
    claim_token uuid
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_event bursar.billing_events;

    v_token uuid:=gen_random_uuid();
    v_environment text:=bursar.current_provider_environment();
    v_envelope jsonb:=COALESCE(p_envelope,'{}'::jsonb);
    v_digest bytea;
    v_received_at timestamptz := now();
    v_resolved_topup_id uuid;
    v_previous_envelope jsonb;
    v_historical_go_reference boolean := false;
    v_dodo_marker jsonb := v_envelope -> '__bursarDodoIdentity';
    v_dodo_identity text;
    v_dodo_parts text[];
    v_resource text;
    v_alias_id text;
    v_old_count integer;
    v_old_event uuid;
    v_alias_version smallint;
    v_alias_event uuid;
    v_alias_conflict boolean := false;
    v_dodo_timestamp text;
    v_dodo_prefix text;
    v_floor_text text;
    v_ceil_text text;
    v_input_identity text;
    v_ms_bucket text;
    v_previous_ms_bucket text;
    v_micro_bucket text;
    v_previous_micro_bucket text;
    v_conflict_event uuid;
    v_exact_identity text;
    v_exact_exists boolean := false;
    v_inserted boolean := false;

BEGIN
    IF NOT bursar.is_nonempty_bounded_text(p_provider, 100)
       OR NOT bursar.is_nonempty_bounded_text(p_event_id, 255)
       OR NOT bursar.is_nonempty_bounded_text(p_event_type, 255)
       OR p_lease_seconds IS NULL
       OR p_lease_seconds<1 OR p_lease_seconds>3600
       OR p_attempt_limit IS NULL
       OR p_attempt_limit<1 OR p_attempt_limit>20
    THEN
        RETURN QUERY SELECT 'invalid_request',NULL::uuid,NULL::uuid;

        RETURN;

    END IF;

    IF NOT bursar.is_bounded_json_object(v_envelope, 1048576)
    THEN
        RETURN QUERY SELECT 'invalid_request',NULL::uuid,NULL::uuid;
        RETURN;
    END IF;

    IF p_provider = 'dodo' AND v_dodo_marker IN ('1'::jsonb, '2'::jsonb, '3'::jsonb) THEN
        v_envelope := v_envelope - '__bursarDodoIdentity';
    END IF;
    IF p_provider = 'dodo' AND v_envelope ->> 'eventId' = p_event_id THEN
        v_input_identity := bursar.dodo_precise_identity(p_event_id);
        v_dodo_parts := regexp_match(p_event_id, '^dodo:(payment|subscription|refund|dispute)\.[a-z_]+:(.+):[0-9]{4}-[0-9]{2}-[0-9]{2}T');
        IF v_input_identity IS NOT NULL AND v_dodo_parts IS NOT NULL THEN
            v_resource := CASE v_dodo_parts[1]
                WHEN 'payment' THEN v_envelope #>> '{payment,providerPaymentId}'
                WHEN 'subscription' THEN v_envelope #>> '{subscription,providerSubscriptionId}'
                WHEN 'refund' THEN v_envelope #>> '{refund,providerRefundId}'
                WHEN 'dispute' THEN v_envelope #>> '{dispute,providerDisputeId}'
            END;
            IF v_resource IS DISTINCT FROM v_dodo_parts[2] THEN v_input_identity := NULL; END IF;
        END IF;
    END IF;
    IF v_dodo_marker IN ('1'::jsonb, '2'::jsonb, '3'::jsonb)
       AND NOT ((v_dodo_marker IN ('1'::jsonb, '3'::jsonb) AND v_input_identity ~ '[.][0-9]{7,}Z$') OR
                (v_dodo_marker = '2'::jsonb AND v_input_identity !~ '[.][0-9]{7,}Z$')) THEN
        v_dodo_identity := v_input_identity;
    END IF;
    IF v_input_identity IS NOT NULL THEN
        v_dodo_timestamp := substring(v_input_identity FROM '([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[.][0-9]+Z)$');
        v_dodo_prefix := left(v_input_identity, length(v_input_identity) - length(v_dodo_timestamp));
        v_floor_text := to_char((left(v_dodo_timestamp, 26) || 'Z')::timestamptz AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US');
        v_ms_bucket := bursar.dodo_identity_bucket(v_input_identity, 3);
        v_micro_bucket := bursar.dodo_identity_bucket(v_input_identity, 6);
        v_previous_ms_bucket := v_dodo_prefix || left(to_char(((v_floor_text || 'Z')::timestamptz - interval '0.001 seconds') AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US'), 23);
        v_previous_micro_bucket := v_dodo_prefix || to_char(((v_floor_text || 'Z')::timestamptz - interval '0.000001 seconds') AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US');
        -- Serialize marked and unmarked writers in the same possible legacy
        -- millisecond bucket, including rounding across its lower boundary.
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
            jsonb_build_array('dodo-event-bucket', bursar.require_tenant_id(), v_environment, LEAST(v_ms_bucket, v_previous_ms_bucket))::text, 0));
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
            jsonb_build_array('dodo-event-bucket', bursar.require_tenant_id(), v_environment, GREATEST(v_ms_bucket, v_previous_ms_bucket))::text, 0));
        SELECT existing.dodo_precise_identity INTO v_exact_identity FROM bursar.billing_events AS existing
        WHERE existing.tenant_id = bursar.require_tenant_id() AND existing.provider = p_provider
          AND existing.provider_environment = v_environment AND existing.provider_event_id = p_event_id;
        v_exact_exists := FOUND;
        IF v_exact_exists THEN v_dodo_identity := v_exact_identity; END IF;
        -- Version 1 may have been marked after the provider SDK truncated the
        -- source timestamp, so it needs the same collision fence as unmarked IDs.
        IF (v_dodo_identity IS NULL OR v_dodo_marker = '1'::jsonb) AND NOT v_exact_exists THEN
            IF v_input_identity ~ '[.][0-9]{7,}Z$' THEN
                SELECT existing.id INTO v_conflict_event FROM bursar.billing_events AS existing
                WHERE existing.tenant_id = bursar.require_tenant_id() AND existing.provider_environment = v_environment
                  AND existing.dodo_precise_identity = v_input_identity LIMIT 1;
            ELSIF p_event_id ~ '[.][0-9]{3}Z$' THEN
                SELECT existing.id INTO v_conflict_event FROM bursar.billing_events AS existing
                WHERE existing.tenant_id = bursar.require_tenant_id() AND existing.provider_environment = v_environment
                  AND ((existing.dodo_precise_identity ~>=~ v_ms_bucket AND existing.dodo_precise_identity ~<~ (v_ms_bucket || '['))
                    OR (existing.dodo_precise_identity ~>=~ v_previous_micro_bucket AND existing.dodo_precise_identity ~<~ (v_previous_micro_bucket || '['))) LIMIT 1;
            ELSE
                SELECT existing.id INTO v_conflict_event FROM bursar.billing_events AS existing
                WHERE existing.tenant_id = bursar.require_tenant_id() AND existing.provider_environment = v_environment
                  AND ((existing.dodo_precise_identity ~>=~ v_micro_bucket AND existing.dodo_precise_identity ~<~ (v_micro_bucket || '['))
                    OR (existing.dodo_precise_identity ~>=~ v_previous_micro_bucket AND existing.dodo_precise_identity ~<~ (v_previous_micro_bucket || '['))) LIMIT 1;
            END IF;
            IF v_conflict_event IS NULL THEN
                -- Old clients may truncate to milliseconds or microseconds,
                -- or round to the adjacent microsecond. Check indexed raw IDs
                -- as well as marked identities; exact stored keys won above.
                v_ceil_text := to_char(((v_floor_text || 'Z')::timestamptz + interval '0.000001 seconds') AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US');
                SELECT existing.id INTO v_conflict_event FROM bursar.billing_events AS existing
                WHERE existing.tenant_id = bursar.require_tenant_id() AND existing.provider = p_provider
                  AND existing.provider_environment = v_environment
                  AND (existing.dodo_precise_identity IS NULL OR COALESCE(existing.dodo_identity_version, 1) = 1)
                  AND ((p_event_id ~ '[.][0-9]{3}Z$' AND (
                         (existing.provider_event_id ~>=~ v_ms_bucket AND existing.provider_event_id ~<~ (v_ms_bucket || '['))
                         OR (existing.provider_event_id ~>=~ v_previous_micro_bucket AND existing.provider_event_id ~<~ (v_previous_micro_bucket || '['))
                         OR existing.provider_event_id = ANY (ARRAY[
                             v_previous_ms_bucket || 'Z',
                             v_dodo_prefix || left(to_char(((v_floor_text || 'Z')::timestamptz + interval '0.001 seconds') AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US'), 23) || 'Z',
                             CASE WHEN right(v_floor_text, 7) = '.000000' THEN v_dodo_prefix || left(v_floor_text, -7) || '+00:00' END
                         ])))
                    OR (p_event_id !~ '[.][0-9]{3}Z$' AND (
                         (existing.provider_event_id ~>=~ v_micro_bucket AND existing.provider_event_id ~<~ (v_micro_bucket || '['))
                         OR (((p_event_id LIKE '%Z' AND existing.provider_event_id LIKE '%+00:00')
                              OR (p_event_id LIKE '%+00:00' AND existing.provider_event_id LIKE '%Z')) AND (
                              (existing.provider_event_id ~>=~ v_previous_micro_bucket AND existing.provider_event_id ~<~ (v_previous_micro_bucket || '['))
                              OR (existing.provider_event_id ~>=~ (v_dodo_prefix || v_ceil_text) AND existing.provider_event_id ~<~ (v_dodo_prefix || v_ceil_text || '['))))
                         OR existing.provider_event_id = ANY (ARRAY[
                             v_ms_bucket || 'Z',
                             CASE WHEN right(v_ceil_text, 3) = '000' THEN v_dodo_prefix || left(v_ceil_text, -3) || 'Z' END,
                             CASE WHEN right(v_floor_text, 7) = '.000000' THEN v_dodo_prefix || left(v_floor_text, -7) || '+00:00' END,
                             CASE WHEN right(v_ceil_text, 7) = '.000000' THEN v_dodo_prefix || left(v_ceil_text, -7) || '+00:00' END,
                             CASE WHEN right(v_previous_micro_bucket, 7) = '.000000' THEN left(v_previous_micro_bucket, -7) || '+00:00' END
                         ])))) LIMIT 1;
            END IF;
            IF v_conflict_event IS NOT NULL THEN
                RETURN QUERY SELECT 'idempotency_conflict', v_conflict_event, NULL::uuid;
                RETURN;
            END IF;
        END IF;
    END IF;
    IF v_dodo_identity IS NOT NULL AND NOT v_exact_exists THEN
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
            jsonb_build_array('dodo-event-identity', bursar.require_tenant_id(), v_environment, v_dodo_identity)::text, 0));
        SELECT existing.provider_event_id, existing.dodo_identity_version, existing.id
        INTO v_alias_id, v_alias_version, v_alias_event FROM bursar.billing_events AS existing
        WHERE existing.tenant_id = bursar.require_tenant_id() AND existing.provider = p_provider
          AND existing.provider_environment = v_environment AND existing.dodo_precise_identity = v_dodo_identity;
        IF v_alias_id IS NOT NULL AND v_alias_id <> p_event_id
           AND (v_dodo_marker = '1'::jsonb OR COALESCE(v_alias_version, 1) = 1) THEN
            v_alias_conflict := true;
        END IF;
        IF v_dodo_marker = '2'::jsonb THEN
            v_ceil_text := to_char(((left(v_dodo_timestamp, 26) || 'Z')::timestamptz + interval '0.000001 seconds') AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US');
        END IF;
        -- An unmarked historical millisecond ID might represent any instant
        -- within that millisecond. Unless the incoming ID is exactly that key,
        -- do not guess whether the two are the same event.
        SELECT count(*), min(existing.id::text)::uuid
        INTO v_old_count, v_old_event FROM bursar.billing_events AS existing
        WHERE existing.tenant_id = bursar.require_tenant_id() AND existing.provider = p_provider
          AND existing.provider_environment = v_environment
          AND (existing.dodo_precise_identity IS NULL OR (
              v_dodo_marker = '2'::jsonb AND COALESCE(existing.dodo_identity_version, 1) = 1
          ))
          AND existing.provider_event_id = ANY (CASE WHEN v_dodo_marker = '2'::jsonb THEN ARRAY[
              p_event_id,
              v_dodo_prefix || v_floor_text || 'Z',
              v_dodo_prefix || v_floor_text || '+00:00',
              v_dodo_prefix || left(v_floor_text, -3) || 'Z',
              CASE WHEN right(v_floor_text, 7) = '.000000' THEN v_dodo_prefix || left(v_floor_text, -7) || '+00:00' END,
              v_dodo_prefix || v_ceil_text || 'Z',
              v_dodo_prefix || v_ceil_text || '+00:00',
              CASE WHEN right(v_ceil_text, 3) = '000' THEN v_dodo_prefix || left(v_ceil_text, -3) || 'Z' END,
              CASE WHEN right(v_ceil_text, 7) = '.000000' THEN v_dodo_prefix || left(v_ceil_text, -7) || '+00:00' END
          ] ELSE ARRAY[
              p_event_id,
              v_dodo_identity,
              left(v_dodo_identity, -1) || '+00:00',
              left(v_dodo_identity, -4) || 'Z',
              CASE WHEN right(v_dodo_identity, 8) = '.000000Z'
                   THEN left(v_dodo_identity, -8) || '+00:00' END
          ] END);
        IF v_old_count > 0 THEN
            IF EXISTS (
                SELECT 1 FROM bursar.billing_events AS existing WHERE existing.tenant_id = bursar.require_tenant_id()
                  AND existing.provider = p_provider AND existing.provider_environment = v_environment
                  AND existing.provider_event_id = p_event_id AND existing.dodo_precise_identity IS NULL
            ) THEN v_alias_id := p_event_id; v_dodo_identity := NULL;
            ELSE RETURN QUERY SELECT 'idempotency_conflict', v_old_event, NULL::uuid; RETURN;
            END IF;
        END IF;
        IF v_alias_conflict AND v_old_count = 0 THEN
            RETURN QUERY SELECT 'idempotency_conflict', v_alias_event, NULL::uuid;
            RETURN;
        END IF;
    END IF;
    v_digest:=extensions.digest(convert_to((CASE WHEN v_dodo_identity IS NULL
        THEN bursar.canonical_billing_event_envelope(v_envelope)
        ELSE jsonb_set(bursar.canonical_billing_event_envelope(v_envelope), '{eventId}', to_jsonb(v_dodo_identity))
    END)::text,'UTF8'),'sha256');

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

    IF v_alias_id IS NULL THEN
    INSERT INTO bursar.billing_events(
        provider,provider_environment,provider_event_id,event_type,cycle_reference,
        settlement_reference,resolved_topup_id,
        envelope_digest,payload_received_at,status,claim_token,claim_expires_at,dodo_precise_identity,dodo_identity_version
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
        v_resolved_topup_id,v_digest,v_received_at,
        'processing',v_token,clock_timestamp()+make_interval(secs=>p_lease_seconds),v_dodo_identity,
        CASE WHEN v_dodo_identity IS NOT NULL THEN (v_dodo_marker #>> '{}')::smallint END
    )
    ON CONFLICT (
        tenant_id,
        provider,
        provider_environment,
        provider_event_id
    ) DO NOTHING
    RETURNING * INTO v_event;
    v_inserted := FOUND;
    END IF;

    IF v_inserted THEN
        IF bursar.current_billing_payload_backend() = 'postgres' THEN
            INSERT INTO bursar.billing_event_payloads(
                event_id,
                received_at,
                envelope
            )
            VALUES(
                v_event.id,
                v_received_at,
                v_envelope
            );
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

        RETURN QUERY SELECT 'claimed',v_event.id,v_token;

        RETURN;

    END IF;

    SELECT * INTO v_event
    FROM bursar.billing_events
    WHERE provider=p_provider
      AND provider_environment=v_environment
      AND provider_event_id=COALESCE(v_alias_id, p_event_id)
    FOR UPDATE;

    -- Unmarked older writers may replay the exact original key of a marked
    -- claim. They do not gain alias matching, but must remain able to replay
    -- that precise key without changing any other envelope field.
    IF v_event.dodo_precise_identity IS NOT NULL AND v_event.provider_event_id = p_event_id
       AND v_envelope ->> 'eventId' = p_event_id THEN
        v_digest := extensions.digest(convert_to(jsonb_set(
            bursar.canonical_billing_event_envelope(v_envelope), '{eventId}', to_jsonb(v_event.dodo_precise_identity)
        )::text, 'UTF8'), 'sha256');
    END IF;

    IF v_event.event_type = p_event_type AND (
       v_event.envelope_digest <> v_digest
       AND v_event.envelope_digest <> extensions.digest(convert_to(v_envelope::text,'UTF8'),'sha256')) THEN
        -- Old claims hashed the original wire spelling. Compare their retained
        -- original payload without rewriting the archive or accepting changes
        -- to opaque fields. Missing/pruned archives remain fail-closed.
        SELECT payload.envelope INTO v_previous_envelope
        FROM bursar.billing_event_payloads AS payload
        WHERE payload.tenant_id = v_event.tenant_id
          AND payload.event_id = v_event.id
          AND payload.received_at = v_event.payload_received_at;
        IF v_previous_envelope IS NULL THEN
            SELECT outbox.payload -> 'envelope' INTO v_previous_envelope
            FROM bursar.event_outbox AS outbox
            WHERE outbox.tenant_id = v_event.tenant_id
              AND outbox.topic = 'billing.webhook_received'
              AND outbox.aggregate_id = v_event.id
            LIMIT 1;
        END IF;
        -- Historical Go invoice/payment reference envelopes always emitted
        -- false for an unspecified subscription cancellation flag. These
        -- event types use the subscription only as a payment reference and
        -- do not apply cancellation state. Never do this for lifecycle events.
        IF p_event_type IN ('invoice.created', 'invoice.paid', 'invoice.payment_failed', 'payment.succeeded', 'payment.failed')
           AND v_previous_envelope #> '{subscription,cancelAtPeriodEnd}' = 'false'::jsonb
           AND v_envelope #> '{subscription,cancelAtPeriodEnd}' IS NULL
           AND extensions.digest(convert_to(v_previous_envelope::text,'UTF8'),'sha256') = v_event.envelope_digest
        THEN
            v_historical_go_reference := bursar.canonical_billing_event_envelope(
                v_previous_envelope #- '{subscription,cancelAtPeriodEnd}'
            ) = bursar.canonical_billing_event_envelope(v_envelope);
        END IF;
    END IF;
    IF v_event.event_type<>p_event_type OR (
        v_event.envelope_digest<>v_digest
        AND v_event.envelope_digest<>extensions.digest(convert_to(v_envelope::text,'UTF8'),'sha256')
        AND NOT v_historical_go_reference
        AND (v_previous_envelope IS NULL OR
             extensions.digest(convert_to(v_previous_envelope::text,'UTF8'),'sha256') <> v_event.envelope_digest OR
             bursar.canonical_billing_event_envelope(v_previous_envelope)
             IS DISTINCT FROM bursar.canonical_billing_event_envelope(v_envelope))
    ) THEN
        RETURN QUERY SELECT 'idempotency_conflict',v_event.id,NULL::uuid;

        RETURN;

    END IF;

    IF v_event.status IN ('completed', 'ignored') THEN
        RETURN QUERY SELECT 'duplicate',v_event.id,NULL::uuid;

        RETURN;

    END IF;

    IF v_event.status='processing' AND v_event.claim_expires_at>clock_timestamp() THEN
        -- Do not acknowledge an in-flight delivery as completed. If the active
        -- worker dies after this request returns, a provider that received a
        -- successful duplicate response may never retry the event.
        RETURN QUERY SELECT 'busy',v_event.id,NULL::uuid;

        RETURN;

    END IF;

    IF v_event.status = 'dead_letter' OR v_event.attempt_count >= p_attempt_limit THEN
        RETURN QUERY SELECT 'max_retries_exceeded', v_event.id, NULL::uuid;
        RETURN;
    END IF;

    UPDATE bursar.billing_events
    SET status='processing',
        resolved_topup_id=COALESCE(resolved_topup_id, v_resolved_topup_id),
        attempt_count=attempt_count+1,
        claim_token=v_token,
        claim_expires_at=clock_timestamp()+make_interval(secs=>p_lease_seconds)
    WHERE id=v_event.id;

    RETURN QUERY SELECT 'claimed',v_event.id,v_token;

END $$;

-- Complete exactly the event lease identified by its current claim token.
CREATE FUNCTION bursar.complete_billing_event(
    p_provider text,
    p_event_id text,
    p_claim_token uuid
)
RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $$
    UPDATE bursar.billing_events
    SET status='completed',claim_token=NULL,claim_expires_at=NULL,
        completed_at=clock_timestamp()
    WHERE provider=p_provider
      AND bursar.is_nonempty_bounded_text(p_provider, 100)
      AND bursar.is_nonempty_bounded_text(p_event_id, 255)
      AND p_claim_token IS NOT NULL
      AND provider_environment=bursar.current_provider_environment()
      AND (provider_event_id=p_event_id OR (
          p_provider = 'dodo' AND dodo_precise_identity IS NOT NULL
          AND dodo_precise_identity = bursar.dodo_precise_identity(p_event_id)
      ))
      AND status='processing'
      AND claim_token=p_claim_token
      AND claim_expires_at>clock_timestamp()
    RETURNING true
$$;

-- Release a claimed provider event into retryable failed state with bounded detail.
CREATE FUNCTION bursar.fail_billing_event(
    p_provider text,
    p_event_id text,
    p_claim_token uuid,
    p_error text DEFAULT NULL
)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_updated boolean;
BEGIN
    IF p_provider IS NULL
       OR p_event_id IS NULL
       OR p_claim_token IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_provider, 100)
       OR NOT bursar.is_nonempty_bounded_text(p_event_id, 255)
       OR (p_error IS NOT NULL
       AND NOT bursar.is_nonempty_bounded_text(p_error, 8192)
       )
    THEN
        RETURN false;
    END IF;

    UPDATE bursar.billing_events
    SET status='failed',
        claim_token=NULL,
        claim_expires_at=NULL,
        last_error=p_error
    WHERE provider=p_provider
      AND provider_environment=bursar.current_provider_environment()
      AND (provider_event_id=p_event_id OR (
          p_provider = 'dodo' AND dodo_precise_identity IS NOT NULL
          AND dodo_precise_identity = bursar.dodo_precise_identity(p_event_id)
      ))
      AND status='processing'
      AND claim_token=p_claim_token
      AND claim_expires_at>clock_timestamp()
    RETURNING true INTO v_updated;

    RETURN COALESCE(v_updated, false);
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
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_pseudonymized boolean;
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

    PERFORM 1
    FROM bursar.billing_events AS event
    WHERE event.id = p_event_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN false;
    END IF;

    UPDATE bursar.billing_events AS event
    SET subject_id = p_subject_id
    WHERE event.id = p_event_id
      AND (
          event.subject_id IS NULL
          OR event.subject_id = p_subject_id
      );

    IF NOT FOUND THEN
        RAISE EXCEPTION 'billing event subject conflict'
            USING ERRCODE = '23505';
    END IF;

    IF v_pseudonymized THEN
        UPDATE bursar.billing_event_payloads AS payload
        SET envelope = jsonb_build_object('pseudonymized', true)
        FROM bursar.billing_events AS event
        WHERE event.id = p_event_id
          AND payload.event_id = event.id
          AND payload.received_at = event.payload_received_at;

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

-- === Credit grants and refunds ===

-- Post one billing grant into its subject account using caller-supplied ledger
-- idempotency, then persist the resulting linkage for later grant-ID replay.
CREATE FUNCTION bursar.grant_billing_credit(
    p_grant_id uuid,
    p_idempotency_key text
)
RETURNS TABLE (
    ledger_entry_id uuid,
    balance_after numeric,
    replayed boolean,
    error_code text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    g bursar.billing_credit_grants;

    v_result record;

    v_bucket text;

    v_kind bursar.ledger_entry_kind;
    v_expiry_policy jsonb;
    v_expires_at timestamptz;
    v_subscription uuid;
    v_lot_behavior text:='separate_lots';
    v_new_lot uuid;
    v_target_lot uuid;
    v_lot_amount numeric;
    v_grant_amount numeric;
    v_account uuid;
    v_cycle_renewal text;
    v_prior_lot record;

BEGIN
    IF p_grant_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_idempotency_key, 255)
    THEN
        RETURN QUERY SELECT NULL::uuid,NULL::numeric,false,'invalid_request';

        RETURN;

    END IF;

    SELECT * INTO g
    FROM bursar.billing_credit_grants
    WHERE id=p_grant_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN QUERY SELECT NULL::uuid,NULL::numeric,false,'missing_grant';

        RETURN;

    END IF;

    IF g.ledger_entry_id IS NOT NULL THEN
        RETURN QUERY
        SELECT g.ledger_entry_id,e.balance_after::numeric,true,NULL::text
        FROM bursar.credit_ledger_entries e
        WHERE e.id=g.ledger_entry_id;

        RETURN;

    END IF;

    IF g.topup_id IS NOT NULL THEN
        SELECT
            topup.bucket_key,
            COALESCE(topup.expiry_policy,bucket.expiry_policy),
            topup.lot_behavior
        INTO v_bucket,v_expiry_policy,v_lot_behavior
        FROM bursar.catalog_topups AS topup
        JOIN bursar.catalog_buckets AS bucket
          ON bucket.catalog_revision_id=topup.catalog_revision_id
         AND bucket.bucket_key=topup.bucket_key
        WHERE topup.id=g.topup_id
          AND topup.catalog_revision_id=g.catalog_revision_id;

        v_kind:='purchase';

    ELSE
        SELECT
            o.cycle_grant_bucket_key,
            o.cycle_grant_expiry_policy,
            s.id,
            o.cycle_grant_renewal
        INTO
            v_bucket,
            v_expiry_policy,
            v_subscription,
            v_cycle_renewal
        FROM bursar.billing_subscriptions s
        JOIN bursar.catalog_offers o ON o.id=s.offer_id
        WHERE s.id=g.subscription_id;

        v_kind:='grant';

    END IF;

    IF v_bucket IS NULL THEN
        SELECT bucket_key,expiry_policy INTO v_bucket,v_expiry_policy
        FROM bursar.catalog_buckets
        WHERE catalog_revision_id=g.catalog_revision_id AND is_default;

    END IF;

    IF v_bucket IS NULL THEN
        RETURN QUERY SELECT NULL::uuid,NULL::numeric,false,'missing_grant_bucket';

        RETURN;

    END IF;

    IF v_expiry_policy IS NULL THEN
        SELECT expiry_policy INTO v_expiry_policy
        FROM bursar.catalog_buckets
        WHERE catalog_revision_id=g.catalog_revision_id
          AND bucket_key=v_bucket;
    END IF;

    v_expires_at:=bursar.expiry_policy_at(
        g.subject_id,g.catalog_revision_id,v_expiry_policy,now(),v_subscription
    );

    v_grant_amount := round(g.configured_credits * g.quantity, 6);

    IF NOT bursar.is_credit_numeric(v_grant_amount)
       OR v_grant_amount <= 0
    THEN
        RETURN QUERY
        SELECT NULL::uuid,NULL::numeric,false,'invalid_grant_amount';
        RETURN;
    END IF;

    SELECT * INTO v_result
    FROM bursar.post_credit(
        g.subject_id,
        v_kind,
        v_grant_amount,
        'billing_grant',
        p_idempotency_key,jsonb_build_object('grant_id',p_grant_id),
        v_bucket,g.catalog_revision_id,v_expires_at,NULL
    );

    IF v_result.error_code IS NULL THEN
        PERFORM set_config('bursar.mutation_context','internal',true);

        UPDATE bursar.billing_credit_grants
        SET ledger_entry_id=v_result.entry_id,
            expiry_policy_snapshot=v_expiry_policy
        WHERE id=g.id;

        SELECT lot.id,lot.account_id,lot.granted
        INTO v_new_lot,v_account,v_lot_amount
        FROM bursar.credit_lots AS lot
        WHERE lot.source_entry_id=v_result.entry_id
        FOR UPDATE;

        IF v_new_lot IS NOT NULL THEN
            UPDATE bursar.credit_lots
            SET source_type=CASE
                    WHEN g.topup_id IS NOT NULL THEN 'topup'
                    ELSE 'subscription_cycle'
                END,
                source_id=g.id,
                expiry_policy_snapshot=v_expiry_policy
            WHERE id=v_new_lot;

            UPDATE bursar.credit_lot_sources AS source
            SET source_type=CASE
                    WHEN g.topup_id IS NOT NULL THEN 'topup'
                    ELSE 'subscription_cycle'
                END,
                source_id=g.id
            WHERE source.ledger_entry_id=v_result.entry_id;
        END IF;

        IF v_new_lot IS NOT NULL AND v_lot_behavior='merge_and_refresh' THEN
            SELECT id INTO v_target_lot
            FROM bursar.credit_lots
            WHERE account_id=v_account
              AND catalog_revision_id=g.catalog_revision_id
              AND bucket_key=v_bucket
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
                    lot_id,ledger_entry_id,amount,source_type,source_id
                )
                VALUES(
                    v_target_lot,v_result.entry_id,v_lot_amount,
                    'topup',g.id
                );
            END IF;
        END IF;

        IF g.subscription_id IS NOT NULL
           AND v_cycle_renewal = 'replace_previous'
        THEN
            FOR v_prior_lot IN
                SELECT
                    lot.id,
                    lot.granted - lot.consumed AS amount
                FROM bursar.billing_credit_grants AS prior_grant
                JOIN bursar.credit_lots AS lot
                  ON lot.source_type = 'subscription_cycle'
                 AND lot.source_id = prior_grant.id
                WHERE prior_grant.subscription_id = g.subscription_id
                  AND prior_grant.id <> g.id
                  AND prior_grant.ledger_entry_id IS NOT NULL
                  AND lot.consumed < lot.granted
                ORDER BY lot.created_at, lot.id
                FOR UPDATE OF lot
            LOOP
                PERFORM bursar.targeted_lot_debit(
                    v_prior_lot.id,
                    'revocation',
                    v_prior_lot.amount,
                    'cycle_replace:' || g.id::text
                        || ':' || v_prior_lot.id::text
                );
            END LOOP;
        END IF;
    END IF;

    RETURN QUERY
    SELECT v_result.entry_id,v_result.balance_after,v_result.replayed,v_result.error_code;

END $$;

-- Reverse a bounded amount of a prior billing grant with refund-scoped
-- idempotency, source-lot clawback, and explicit debt for consumed credits.
CREATE FUNCTION bursar.post_billing_refund(
    p_refund_id uuid,
    p_grant_id uuid,
    p_amount_minor bigint,
    p_idempotency_key text
)
RETURNS TABLE (
    ledger_entry_id uuid,
    balance_after numeric,
    replayed boolean,
    error_code text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    r bursar.billing_refunds;

    g bursar.billing_credit_grants;

    a bursar.billing_refund_grants;

    v_entry uuid;

    v_balance numeric;

    v_result record;

BEGIN
    IF p_refund_id IS NULL
       OR p_grant_id IS NULL
       OR NOT bursar.is_positive_safe_integer(p_amount_minor)
       OR NOT bursar.is_nonempty_text(p_idempotency_key)
       OR NOT bursar.is_bounded_text(p_idempotency_key, 255)
    THEN
        RETURN QUERY SELECT NULL::uuid,NULL::numeric,false,'invalid_request';

        RETURN;

    END IF;

    SELECT * INTO r FROM bursar.billing_refunds WHERE id=p_refund_id FOR UPDATE;

    SELECT * INTO g FROM bursar.billing_credit_grants WHERE id=p_grant_id FOR UPDATE;

    IF r.id IS NULL OR g.id IS NULL THEN
        RETURN QUERY SELECT NULL::uuid,NULL::numeric,false,'missing_refund_or_grant';

        RETURN;

    END IF;

    IF r.status <> 'succeeded' THEN
        RETURN QUERY
        SELECT NULL::uuid,NULL::numeric,false,'refund_not_succeeded';
        RETURN;
    END IF;

    IF g.ledger_entry_id IS NULL THEN
        RETURN QUERY SELECT NULL::uuid,NULL::numeric,false,'grant_not_posted';
        RETURN;
    END IF;

    SELECT * INTO a
    FROM bursar.billing_refund_grants
    WHERE refund_id=p_refund_id AND grant_id=p_grant_id
    FOR UPDATE;

    IF FOUND THEN
        IF a.amount_minor<>p_amount_minor THEN
            RETURN QUERY SELECT NULL::uuid,NULL::numeric,false,'idempotency_conflict';

            RETURN;

        END IF;

        IF a.ledger_entry_id IS NOT NULL THEN
            RETURN QUERY
            SELECT a.ledger_entry_id,e.balance_after::numeric,true,NULL::text
            FROM bursar.credit_ledger_entries e
            WHERE e.id=a.ledger_entry_id;

            RETURN;

        END IF;

    ELSE
        INSERT INTO bursar.billing_refund_grants(refund_id,grant_id,amount_minor)
        VALUES (p_refund_id,p_grant_id,p_amount_minor)
        RETURNING * INTO a;

    END IF;

    -- Persist zero-rounded allocations so subsequent partial refunds include
    -- their money in the cumulative rounding calculation.
    IF a.credit_amount = 0 THEN
        RETURN QUERY SELECT NULL::uuid,NULL::numeric,false,'refund_credit_rounds_to_zero';
        RETURN;
    END IF;

    -- Claw back the refunded grant's own remaining credits. If those credits
    -- were already consumed, the remainder becomes explicit refund debt
    -- instead of silently taking credits purchased by a different grant.
    SELECT * INTO v_result FROM bursar.clawback_credit_source(
        g.ledger_entry_id,
        a.credit_amount,
        p_idempotency_key,
        jsonb_build_object(
            'refund_id', p_refund_id,
            'grant_id', p_grant_id,
            'amount_minor', p_amount_minor
        )
    );

    IF v_result.error_code IS NOT NULL THEN
        RETURN QUERY SELECT NULL::uuid,NULL::numeric,false,v_result.error_code;

        RETURN;

    END IF;

    v_entry := v_result.entry_id;

    UPDATE bursar.billing_refund_grants
    SET ledger_entry_id=v_entry
    WHERE refund_id=p_refund_id AND grant_id=p_grant_id;

    SELECT e.balance_after INTO v_balance
    FROM bursar.credit_ledger_entries e
    WHERE e.id=v_entry;

    RETURN QUERY SELECT v_entry,v_balance,false,NULL::text;

EXCEPTION
    WHEN unique_violation THEN
        RETURN QUERY SELECT NULL::uuid,NULL::numeric,false,'idempotency_conflict';

    WHEN check_violation OR foreign_key_violation THEN
        RETURN QUERY SELECT NULL::uuid,NULL::numeric,false,'invalid_refund_allocation';

END $$;

-- Migration: 019_billing_lifecycle_rpc.sql
-- Purpose: Define provider-event leasing and entitlement conflict RPCs.
-- Depends on: Billing events, subscriptions, and provider identities.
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
        -- dodo_precise_identity already normalized the UTC timestamp to at least six digits.
        v_floor_text := left(v_dodo_timestamp, 26);
        v_ms_bucket := v_dodo_prefix || left(v_floor_text, 23);
        v_micro_bucket := v_dodo_prefix || v_floor_text;
        v_ceil_text := to_char(((v_floor_text || 'Z')::timestamptz + interval '0.000001 seconds') AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US');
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
    v_digest:=pg_catalog.sha256(convert_to((CASE WHEN v_dodo_identity IS NULL
        THEN bursar.canonical_billing_event_envelope(v_envelope)
        ELSE jsonb_set(bursar.canonical_billing_event_envelope(v_envelope), '{eventId}', to_jsonb(v_dodo_identity))
    END)::text,'UTF8'));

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
        v_digest := pg_catalog.sha256(convert_to(jsonb_set(
            bursar.canonical_billing_event_envelope(v_envelope), '{eventId}', to_jsonb(v_event.dodo_precise_identity)
        )::text, 'UTF8'));
    END IF;

    IF v_event.event_type = p_event_type AND (
       v_event.envelope_digest <> v_digest
       AND v_event.envelope_digest <> pg_catalog.sha256(convert_to(v_envelope::text,'UTF8'))) THEN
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
           AND pg_catalog.sha256(convert_to(v_previous_envelope::text,'UTF8')) = v_event.envelope_digest
        THEN
            v_historical_go_reference := bursar.canonical_billing_event_envelope(
                v_previous_envelope #- '{subscription,cancelAtPeriodEnd}'
            ) = bursar.canonical_billing_event_envelope(v_envelope);
        END IF;
    END IF;
    IF v_event.event_type<>p_event_type OR (
        v_event.envelope_digest<>v_digest
        AND v_event.envelope_digest<>pg_catalog.sha256(convert_to(v_envelope::text,'UTF8'))
        AND NOT v_historical_go_reference
        AND (v_previous_envelope IS NULL OR
             pg_catalog.sha256(convert_to(v_previous_envelope::text,'UTF8')) <> v_event.envelope_digest OR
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
    WHERE provider = p_provider
      AND provider_environment = bursar.current_provider_environment()
      AND (provider_event_id = p_event_id OR (
          p_provider = 'dodo' AND dodo_precise_identity IS NOT NULL
          AND dodo_precise_identity = bursar.dodo_precise_identity(p_event_id)
      ))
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

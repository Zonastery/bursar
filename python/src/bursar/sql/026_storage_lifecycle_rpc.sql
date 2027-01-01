-- Migration: 026_storage_lifecycle_rpc.sql
-- Purpose: Define retention settings, outbox leasing, exports, and storage maintenance.
-- Depends on: Storage settings, outbox, usage/billing payload partitions, and pg_partman.
-- Security: Operator-owned SECURITY DEFINER RPCs expose bounded cross-tenant work;
--   tenant operations require matching context and outbox claims use lease tokens.
--
-- Contents
--   1. Retention settings
--   2. Outbox claim and dead-letter lifecycle
--   3. Optional export projections and archive pointers
--   4. Bounded row and partition maintenance
--   5. pg_partman registration and catalog comments

-- ---------------------------------------------------------------------------
-- 1. Retention settings
-- ---------------------------------------------------------------------------

-- Atomically revise retention and work budgets while proving quota-event
-- retention still covers every published rolling window and correction horizon.
CREATE FUNCTION bursar.configure_storage(
    p_usage_payload_retention_days integer DEFAULT NULL,
    p_quota_event_retention_days integer DEFAULT NULL,
    p_quota_max_lateness_seconds integer DEFAULT NULL,
    p_quota_correction_window_days integer DEFAULT NULL,
    p_quota_retention_safety_days integer DEFAULT NULL,
    p_billing_payload_retention_days integer DEFAULT NULL,
    p_quota_notification_retention_days integer DEFAULT NULL,
    p_terminal_lease_payload_retention_days integer DEFAULT NULL,
    p_usage_rollup_retention_days integer DEFAULT NULL,
    p_outbox_delivered_retention_days integer DEFAULT NULL,
    p_outbox_max_retention_days integer DEFAULT NULL,
    p_maintenance_interval_seconds integer DEFAULT NULL,
    p_maintenance_batch_size integer DEFAULT NULL,
    p_maintenance_lock_timeout_ms integer DEFAULT NULL
)
RETURNS bursar.storage_settings
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_result bursar.storage_settings;
    v_required_quota_seconds bigint;
    v_retention_seconds bigint;
BEGIN
    IF current_setting('transaction_isolation') NOT IN ('read committed', 'read uncommitted') THEN
        RAISE EXCEPTION 'storage configuration requires read committed isolation'
            USING ERRCODE = '0A000';
    END IF;
    -- Quota publication holds the shared counterpart through commit, so its
    -- new window is visible before retention is checked and reduced.
    PERFORM pg_advisory_xact_lock(
        hashtextextended('bursar.quota.retention', 0)
    );
    UPDATE bursar.storage_settings
    SET updated_at = now(),
        usage_payload_retention_days = COALESCE(p_usage_payload_retention_days, usage_payload_retention_days),
        quota_event_retention_days = COALESCE(p_quota_event_retention_days, quota_event_retention_days),
        quota_max_lateness_seconds = COALESCE(p_quota_max_lateness_seconds, quota_max_lateness_seconds),
        quota_correction_window_days = COALESCE(p_quota_correction_window_days, quota_correction_window_days),
        quota_retention_safety_days = COALESCE(p_quota_retention_safety_days, quota_retention_safety_days),
        billing_payload_retention_days = COALESCE(p_billing_payload_retention_days, billing_payload_retention_days),
        quota_notification_retention_days = COALESCE(
            p_quota_notification_retention_days, quota_notification_retention_days
        ),
        terminal_lease_payload_retention_days = COALESCE(
            p_terminal_lease_payload_retention_days, terminal_lease_payload_retention_days
        ),
        usage_rollup_retention_days = COALESCE(p_usage_rollup_retention_days, usage_rollup_retention_days),
        outbox_delivered_retention_days = COALESCE(p_outbox_delivered_retention_days, outbox_delivered_retention_days),
        outbox_max_retention_days = COALESCE(p_outbox_max_retention_days, outbox_max_retention_days),
        maintenance_interval_seconds = COALESCE(p_maintenance_interval_seconds, maintenance_interval_seconds),
        maintenance_batch_size = COALESCE(p_maintenance_batch_size, maintenance_batch_size),
        maintenance_lock_timeout_ms = COALESCE(p_maintenance_lock_timeout_ms, maintenance_lock_timeout_ms)
    WHERE singleton
    RETURNING * INTO v_result;

    -- Validate the exact row written under the publication lock. A failure
    -- rolls back the update as well as any other effects of this call.
    v_retention_seconds := v_result.quota_event_retention_days * 86400::bigint;
    SELECT COALESCE(max(bursar.policy_duration_seconds(quota.window_policy)), 0)
        + v_result.quota_max_lateness_seconds
        + v_result.quota_correction_window_days * 86400::bigint
        + v_result.quota_retention_safety_days * 86400::bigint
    INTO v_required_quota_seconds
    FROM bursar.catalog_plan_quotas AS quota;

    IF v_required_quota_seconds > v_retention_seconds THEN
        RAISE EXCEPTION
            'configured quota retention is shorter than published rolling windows'
            USING ERRCODE = '23514',
                  DETAIL = format(
                      'required=%s seconds configured=%s seconds',
                      v_required_quota_seconds,
                      v_retention_seconds
                  );
    END IF;

    RETURN v_result;
END
$$;

-- ---------------------------------------------------------------------------
-- 2. Outbox claim and dead-letter lifecycle
-- ---------------------------------------------------------------------------

-- Reject a missing or mismatched tenant before invoking any outbox operation.
-- Only the global operator entry points accept a NULL scope.
CREATE FUNCTION bursar.require_outbox_tenant(p_tenant_id uuid)
RETURNS uuid
LANGUAGE plpgsql
STABLE
SET search_path TO ''
AS $$
BEGIN
    IF p_tenant_id IS NULL OR p_tenant_id IS DISTINCT FROM bursar.current_tenant_id() THEN
        RAISE EXCEPTION 'outbox tenant context does not match request' USING ERRCODE = '42501';
    END IF;
    RETURN p_tenant_id;
END
$$;

CREATE TYPE bursar.outbox_claim AS (
    event_id bigint,
    tenant_id uuid,
    topic text,
    aggregate_type text,
    aggregate_id uuid,
    payload_version smallint,
    payload jsonb,
    claim_token uuid,
    attempt_count integer,
    created_at timestamptz
);

-- Keep the global and tenant queues on their respective indexes even after
-- repeated calls with different tenants and optional topic filters.
CREATE FUNCTION bursar.claim_outbox_events(
    p_limit integer DEFAULT 100,
    p_lease_seconds integer DEFAULT 60,
    p_topics text [] DEFAULT NULL,
    p_scope_tenant uuid DEFAULT NULL
)
RETURNS SETOF bursar.outbox_claim
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
SET plan_cache_mode TO 'force_custom_plan'
AS $$
DECLARE
    -- Sample once for an indexable queue cutoff, even in a long transaction.
    v_now timestamptz := clock_timestamp();
BEGIN
    -- Global workers can drain events even after tenant deactivation.
    IF p_scope_tenant IS NOT NULL THEN
        PERFORM bursar.require_outbox_tenant(p_scope_tenant);
    END IF;

    IF p_limit IS NULL
       OR p_lease_seconds IS NULL
       OR p_limit NOT BETWEEN 1 AND 1000
       OR p_lease_seconds NOT BETWEEN 1 AND 3600
       OR (
           p_topics IS NOT NULL
           AND (
               array_ndims(p_topics) IS DISTINCT FROM 1
               OR cardinality(p_topics) NOT BETWEEN 1 AND 64
               OR EXISTS (
                   SELECT 1
                   FROM unnest(p_topics) AS requested(topic)
                   WHERE NOT bursar.is_nonempty_bounded_text(
                       requested.topic,
                       255
                   )
               )
           )
       )
    THEN
        RAISE EXCEPTION 'invalid outbox claim request'
            USING ERRCODE = '22023';
    END IF;

    RETURN QUERY
    WITH claimed AS (
        SELECT outbox.id
        FROM bursar.event_outbox AS outbox
        WHERE (p_scope_tenant IS NULL OR outbox.tenant_id = p_scope_tenant)
          AND (p_scope_tenant IS NULL OR EXISTS (
              SELECT 1 FROM bursar.tenants WHERE id = p_scope_tenant AND status = 'active'
          ))
          AND outbox.status IN ('pending', 'processing')
          AND outbox.available_at <= v_now
          -- With one topic, equality lets the index provide the queue order
          -- and stop at the batch limit without sorting the entire backlog.
          AND CASE
              WHEN p_topics IS NULL THEN true
              WHEN cardinality(p_topics) = 1 THEN outbox.topic = p_topics[array_lower(p_topics, 1)]
              ELSE outbox.topic = ANY(p_topics)
          END
        ORDER BY outbox.available_at, outbox.created_at, outbox.id
        FOR UPDATE SKIP LOCKED
        LIMIT p_limit
    )
    UPDATE bursar.event_outbox AS outbox
    SET status = 'processing',
        claim_token = gen_random_uuid(),
        available_at = clock_timestamp() + make_interval(secs => p_lease_seconds),
        attempt_count = outbox.attempt_count + 1,
        last_error = NULL
    FROM claimed
    WHERE outbox.id = claimed.id
    RETURNING
        outbox.id,
        outbox.tenant_id,
        outbox.topic,
        outbox.aggregate_type,
        outbox.aggregate_id,
        outbox.payload_version,
        outbox.payload,
        outbox.claim_token,
        outbox.attempt_count,
        outbox.created_at;
END
$$;

-- SDK workers can only claim for one active, context-bound tenant.
CREATE FUNCTION bursar.claim_tenant_outbox_events(
    p_tenant_id uuid,
    p_limit integer DEFAULT 100,
    p_lease_seconds integer DEFAULT 60,
    p_topics text [] DEFAULT NULL
)
RETURNS SETOF bursar.outbox_claim
LANGUAGE sql
SECURITY INVOKER
SET search_path TO ''
AS $$
    SELECT * FROM bursar.claim_outbox_events(
        p_limit, p_lease_seconds, p_topics, bursar.require_outbox_tenant(p_tenant_id)
    )
$$;

-- Extend one tenant-bound live claim only when its token still owns the event.
CREATE FUNCTION bursar.renew_tenant_outbox_claim(
    p_tenant_id uuid,
    p_event_id bigint,
    p_claim_token uuid,
    p_lease_seconds integer
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
BEGIN
    PERFORM bursar.require_outbox_tenant(p_tenant_id);

    IF p_event_id IS NULL
       OR p_event_id <= 0
       OR p_claim_token IS NULL
       OR p_lease_seconds IS NULL
       OR p_lease_seconds NOT BETWEEN 1 AND 3600
    THEN
        RAISE EXCEPTION 'invalid outbox renewal request'
            USING ERRCODE = '22023';
    END IF;

    UPDATE bursar.event_outbox
    SET available_at = GREATEST(
            available_at,
            clock_timestamp() + make_interval(secs => p_lease_seconds)
        )
    WHERE tenant_id = p_tenant_id
      AND id = p_event_id
      AND status = 'processing'
      AND claim_token = p_claim_token
      AND available_at > clock_timestamp();

    RETURN FOUND;
END
$$;

-- Delivery requires the exact unexpired claim, including for global workers.
CREATE FUNCTION bursar.complete_outbox_event(
    p_event_id bigint,
    p_claim_token uuid,
    p_scope_tenant uuid DEFAULT NULL
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
BEGIN
    IF p_scope_tenant IS NOT NULL THEN
        PERFORM bursar.require_outbox_tenant(p_scope_tenant);
    END IF;

    IF p_event_id IS NULL OR p_event_id <= 0 OR p_claim_token IS NULL THEN
        RAISE EXCEPTION 'invalid outbox completion request'
            USING ERRCODE = '22023';
    END IF;

    UPDATE bursar.event_outbox
    SET status = 'delivered',
        claim_token = NULL,
        delivered_at = clock_timestamp()
    WHERE id = p_event_id
      AND (p_scope_tenant IS NULL OR tenant_id = p_scope_tenant)
      AND status = 'processing'
      AND claim_token = p_claim_token
      AND available_at > clock_timestamp();

    RETURN FOUND;
END
$$;

-- Mark one tenant-bound claimed event delivered and clear its lease state.
CREATE FUNCTION bursar.complete_tenant_outbox_event(
    p_tenant_id uuid,
    p_event_id bigint,
    p_claim_token uuid
)
RETURNS boolean
LANGUAGE sql
SECURITY INVOKER
SET search_path TO ''
AS $$
    SELECT bursar.complete_outbox_event(
        p_event_id, p_claim_token, bursar.require_outbox_tenant(p_tenant_id)
    )
$$;

-- Store only bounded diagnostic codes, since dead-letter readers see last_error.
CREATE FUNCTION bursar.fail_outbox_event(
    p_event_id bigint,
    p_claim_token uuid,
    p_error text,
    p_retry_delay_seconds integer DEFAULT 30,
    p_attempt_limit integer DEFAULT 10,
    p_scope_tenant uuid DEFAULT NULL
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
BEGIN
    IF p_scope_tenant IS NOT NULL THEN
        PERFORM bursar.require_outbox_tenant(p_scope_tenant);
    END IF;

    IF p_event_id IS NULL
       OR p_event_id <= 0
       OR p_claim_token IS NULL
       OR p_retry_delay_seconds IS NULL
       OR p_attempt_limit IS NULL
       OR p_retry_delay_seconds NOT BETWEEN 0 AND 86400
       OR p_attempt_limit NOT BETWEEN 1 AND 100
       OR NOT bursar.is_nonempty_bounded_text(p_error, 257)
       OR p_error !~ '^[A-Za-z][A-Za-z0-9_.-]{0,127}:[A-Za-z][A-Za-z0-9_.-]{0,127}$'
    THEN
        RAISE EXCEPTION 'invalid outbox failure request'
            USING ERRCODE = '22023';
    END IF;

    UPDATE bursar.event_outbox
    SET status = CASE
            WHEN attempt_count >= p_attempt_limit THEN 'dead_letter'
            ELSE 'pending'
        END,
        claim_token = NULL,
        available_at = clock_timestamp() + make_interval(secs => p_retry_delay_seconds),
        last_error = p_error
    WHERE id = p_event_id
      AND (p_scope_tenant IS NULL OR tenant_id = p_scope_tenant)
      AND status = 'processing'
      AND claim_token = p_claim_token
      AND available_at > clock_timestamp();

    RETURN FOUND;
END
$$;

-- Release a tenant-bound claim for delayed retry or dead-letter it at the
-- attempt ceiling, retaining bounded diagnostic detail.
CREATE FUNCTION bursar.fail_tenant_outbox_event(
    p_tenant_id uuid,
    p_event_id bigint,
    p_claim_token uuid,
    p_error text,
    p_retry_delay_seconds integer DEFAULT 30,
    p_attempt_limit integer DEFAULT 10
)
RETURNS boolean
LANGUAGE sql
SECURITY INVOKER
SET search_path TO ''
AS $$
    SELECT bursar.fail_outbox_event(
        p_event_id, p_claim_token, p_error, p_retry_delay_seconds, p_attempt_limit,
        bursar.require_outbox_tenant(p_tenant_id)
    )
$$;

-- The tenant runtime owns this view, so its forced RLS policy scopes the
-- input before aggregation. A queue without events still returns one row.
CREATE VIEW bursar.outbox_stats WITH (security_barrier = TRUE) AS
SELECT
    (SELECT bursar.require_tenant_id()) AS tenant_id,
    count(*) FILTER (WHERE status = 'pending') AS pending_count,
    count(*) FILTER (WHERE status = 'processing') AS processing_count,
    count(*) FILTER (WHERE status = 'delivered') AS delivered_count,
    count(*) FILTER (WHERE status = 'dead_letter') AS dead_letter_count,
    min(available_at) FILTER (WHERE status = 'pending') AS oldest_pending_at
FROM bursar.event_outbox;

-- Reset one tenant-bound dead letter for a fresh bounded delivery lifecycle.
CREATE FUNCTION bursar.requeue_outbox_dead_letter(
    p_tenant_id uuid,
    p_event_id bigint
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
BEGIN
    PERFORM bursar.require_outbox_tenant(p_tenant_id);

    IF p_event_id IS NULL OR p_event_id <= 0 THEN
        RAISE EXCEPTION 'invalid outbox requeue request'
            USING ERRCODE = '22023';
    END IF;

    UPDATE bursar.event_outbox
    SET status = 'pending',
        attempt_count = 0,
        available_at = clock_timestamp(),
        claim_token = NULL,
        last_error = NULL,
        delivered_at = NULL
    WHERE tenant_id = p_tenant_id
      AND id = p_event_id
      AND status = 'dead_letter';

    RETURN FOUND;
END
$$;

-- Tenant-specific usage routing is changed only through a paused cutover.
CREATE FUNCTION bursar.begin_usage_backend_cutover(
    p_tenant uuid, p_target text, p_cutoff timestamptz
)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' SET TimeZone TO 'UTC'
AS $$
DECLARE
    v_tenant record;
BEGIN
    IF p_tenant IS NULL OR p_target IS NULL OR p_target NOT IN ('postgres', 'clickhouse')
       OR p_cutoff IS NULL OR pg_catalog.isfinite(p_cutoff) IS NOT TRUE OR p_cutoff > now() THEN
        RAISE EXCEPTION 'invalid usage cutover request' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('bursar.usage.cutover.retention', 0));
    PERFORM pg_advisory_xact_lock(hashtextextended('bursar.usage.backend:' || p_tenant::text, 0));
    SELECT usage_backend, usage_cutover_target, usage_cutover_cutoff INTO v_tenant
    FROM bursar.tenants WHERE id = p_tenant AND status = 'active' FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'active tenant not found' USING ERRCODE = '22023';
    END IF;
    IF v_tenant.usage_cutover_target IS NOT NULL THEN
        IF v_tenant.usage_cutover_target <> p_target THEN
            RAISE EXCEPTION 'different usage cutover already in progress' USING ERRCODE = '55000';
        END IF;
    ELSIF v_tenant.usage_backend = p_target THEN
        RAISE EXCEPTION 'usage backend is already selected' USING ERRCODE = '55000';
    ELSE
        IF EXISTS (
            SELECT 1 FROM bursar.credit_usage_charges AS charge
            WHERE charge.tenant_id = p_tenant
              AND charge.event_at < p_cutoff
              AND (
                  charge.billing_disposition = 'record_only'
                  OR charge.event_at >= now() - make_interval(days => (
                      SELECT usage_payload_retention_days FROM bursar.storage_settings WHERE singleton
                  ))
              )
              AND (
                  v_tenant.usage_backend = 'postgres'
                  OR NOT EXISTS (
                      SELECT 1 FROM bursar.usage_charge_payloads AS payload
                      WHERE payload.tenant_id = p_tenant AND payload.charge_id = charge.id
                        AND payload.event_at = charge.event_at
                  )
              )
        ) THEN
            RAISE EXCEPTION 'cutover cutoff would truncate retained usage history'
                USING ERRCODE = '55000';
        END IF;
        IF EXISTS (
            SELECT 1 FROM bursar.credit_usage_charges AS charge
            WHERE charge.tenant_id = p_tenant
              AND charge.billing_disposition = 'billable'
              AND charge.event_at < p_cutoff
              AND charge.event_at >= (((now() - make_interval(days => (
                  SELECT usage_rollup_retention_days FROM bursar.storage_settings WHERE singleton
              )))::date)::timestamp AT TIME ZONE 'UTC')
              AND (
                  v_tenant.usage_backend = 'postgres'
                  OR NOT EXISTS (
                      SELECT 1 FROM bursar.usage_rollup_contributions AS contribution
                      WHERE contribution.tenant_id = p_tenant AND contribution.charge_id = charge.id
                        AND contribution.event_at = charge.event_at
                  )
              )
        ) THEN
            RAISE EXCEPTION 'cutover cutoff would truncate retained usage analytics'
                USING ERRCODE = '55000';
        END IF;
        DELETE FROM bursar.usage_backend_cutover_items WHERE tenant_id = p_tenant;
        UPDATE bursar.tenants SET usage_cutover_target = p_target, usage_cutover_cutoff = p_cutoff
        WHERE id = p_tenant;
    END IF;
    -- A resumed cutover keeps its original cutoff, even if the caller supplies a new one.
    RETURN jsonb_build_object(
        'backend', v_tenant.usage_backend,
        'target', p_target,
        'cutoff', COALESCE(v_tenant.usage_cutover_cutoff, p_cutoff)
    );
END
$$;

CREATE FUNCTION bursar.abort_usage_backend_cutover(p_tenant uuid)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('bursar.usage.backend:' || p_tenant::text, 0));
    DELETE FROM bursar.usage_backend_cutover_items WHERE tenant_id = p_tenant;
    UPDATE bursar.tenants SET usage_cutover_target = NULL, usage_cutover_cutoff = NULL
    WHERE id = p_tenant AND status = 'active';
    IF NOT FOUND THEN RAISE EXCEPTION 'active tenant not found' USING ERRCODE = '22023'; END IF;
END
$$;

-- Build a record from already joined rows. Exports keep fixed-scale amounts,
-- while cutover comparisons use canonical decimal strings.
CREATE FUNCTION bursar.usage_charge_export_json(
    charge bursar.credit_usage_charges,
    p_subject_id uuid,
    payload bursar.usage_charge_payloads,
    p_fixed_scale boolean
)
RETURNS jsonb LANGUAGE sql STABLE SET search_path TO '' AS $$
    SELECT jsonb_build_object(
        'tenant_id', (charge).tenant_id, 'charge_id', (charge).id,
        'account_id', (charge).account_id, 'subject_id', p_subject_id,
        'operation', (charge).operation, 'feature', (payload).feature,
        'model', (payload).model, 'region', (payload).region,
        'measures', (payload).measures, 'dimensions', (payload).dimensions,
        'metadata', (payload).metadata,
        'requested', CASE WHEN p_fixed_scale THEN (charge).requested::text
            ELSE bursar.digest_numeric_text((charge).requested) END,
        'charged', CASE WHEN p_fixed_scale THEN (charge).charged::text
            ELSE bursar.digest_numeric_text((charge).charged) END,
        'allowance_covered', CASE WHEN p_fixed_scale THEN (charge).allowance_covered::text
            ELSE bursar.digest_numeric_text((charge).allowance_covered) END,
        'billing_disposition', (charge).billing_disposition,
        'catalog_revision_id', (charge).catalog_revision_id, 'plan_id', (charge).plan_id,
        'rate_card_key', (charge).rate_card_key,
        'pricing_snapshot', CASE WHEN (payload).charge_id IS NOT NULL THEN bursar.usage_pricing_snapshot(charge) END,
        'ledger_entry_id', (charge).ledger_entry_id, 'correction_of_charge_id', (charge).correction_of_charge_id,
        'idempotency_key', (charge).idempotency_key,
        'request_digest', encode((charge).request_digest, 'hex'),
        'event_at', (charge).event_at, 'created_at', (charge).created_at,
        'payload_available', (payload).charge_id IS NOT NULL
    )
$$;

CREATE FUNCTION bursar.list_usage_cutover_postgres(
    p_tenant uuid, p_after_event timestamptz, p_after_charge uuid, p_limit integer
)
RETURNS SETOF jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_cutoff timestamptz;
BEGIN
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 1000
       OR ((p_after_event IS NULL) <> (p_after_charge IS NULL)) THEN
        RAISE EXCEPTION 'invalid usage cutover page' USING ERRCODE = '22023';
    END IF;
    SELECT usage_cutover_cutoff INTO v_cutoff FROM bursar.tenants
    WHERE id = p_tenant AND status = 'active' AND usage_backend = 'postgres'
      AND usage_cutover_target = 'clickhouse';
    IF v_cutoff IS NULL THEN
        RAISE EXCEPTION 'postgres to clickhouse cutover is not active' USING ERRCODE = '55000';
    END IF;
    RETURN QUERY
    SELECT bursar.usage_charge_export_json(charge, account.subject_id, payload, false)
    FROM bursar.credit_usage_charges AS charge
    JOIN bursar.credit_accounts AS account
      ON account.tenant_id = charge.tenant_id AND account.id = charge.account_id
    LEFT JOIN bursar.usage_charge_payloads AS payload
      ON payload.tenant_id = charge.tenant_id AND payload.charge_id = charge.id
     AND payload.event_at = charge.event_at
    WHERE charge.tenant_id = p_tenant AND charge.event_at >= v_cutoff
      AND (p_after_event IS NULL OR (charge.event_at, charge.id) > (p_after_event, p_after_charge))
    ORDER BY charge.event_at, charge.id LIMIT p_limit;
END
$$;
-- Restore one ClickHouse projection without repeating ledger or outbox effects.
-- Existing facts must match exactly; only expired record-only receipts may be
-- reconstructed. ON CONFLICT avoids repeating rollup triggers on retries.
CREATE FUNCTION bursar.import_usage_cutover_item(p_tenant uuid, p_item jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_cutoff timestamptz;
    v_id uuid := (p_item->>'charge_id')::uuid;
    v_account uuid := (p_item->>'account_id')::uuid;
    v_event timestamptz := (p_item->>'event_at')::timestamptz;
    v_result jsonb;
    v_expected jsonb;
BEGIN
    -- Finish and abort hold the exclusive tenant backend lock.
    PERFORM pg_advisory_xact_lock_shared(hashtextextended('bursar.usage.backend:' || p_tenant::text, 0));
    SELECT usage_cutover_cutoff INTO v_cutoff FROM bursar.tenants
    WHERE id = p_tenant AND status = 'active' AND usage_backend = 'clickhouse'
      AND usage_cutover_target = 'postgres';
    IF v_cutoff IS NULL THEN
        RAISE EXCEPTION 'clickhouse to postgres cutover is not active' USING ERRCODE = '55000';
    END IF;
    IF p_item IS NULL OR (p_item->>'tenant_id')::uuid IS DISTINCT FROM p_tenant
       OR v_event IS NULL OR v_event < v_cutoff
       OR NOT EXISTS (SELECT 1 FROM bursar.credit_accounts
           WHERE tenant_id = p_tenant AND id = v_account
             AND subject_id = (p_item->>'subject_id')::uuid) THEN
        RAISE EXCEPTION 'invalid cutover item identity' USING ERRCODE = '22023';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM bursar.credit_usage_charges
                   WHERE tenant_id = p_tenant AND id = v_id) THEN
        IF p_item->>'billing_disposition' <> 'record_only' THEN
            RAISE EXCEPTION 'billable usage receipt missing' USING ERRCODE = '55000';
        END IF;
        INSERT INTO bursar.credit_usage_charges (
            tenant_id, id, account_id, operation, event_at, requested, charged,
            allowance_covered, billing_disposition,
            catalog_revision_id, plan_id, rate_card_key, ledger_entry_id,
            correction_of_charge_id, idempotency_key, request_digest, created_at
        ) VALUES (
            p_tenant, v_id, v_account, p_item->>'operation', v_event,
            (p_item->>'requested')::numeric, (p_item->>'charged')::numeric,
            (p_item->>'allowance_covered')::numeric,
            p_item->>'billing_disposition', (p_item->>'catalog_revision_id')::uuid,
            (p_item->>'plan_id')::uuid, p_item->>'rate_card_key', (p_item->>'ledger_entry_id')::uuid,
            (p_item->>'correction_of_charge_id')::uuid, p_item->>'idempotency_key',
            decode(p_item->>'request_digest', 'hex'), (p_item->>'created_at')::timestamptz
        );
    END IF;
    INSERT INTO bursar.usage_charge_payloads (
        tenant_id, charge_id, event_at, measures, feature, model, region,
        dimensions, metadata
    ) VALUES (
        p_tenant, v_id, v_event, p_item->'measures', p_item->>'feature',
        p_item->>'model', p_item->>'region', p_item->'dimensions', p_item->'metadata'
    ) ON CONFLICT (event_at, charge_id) DO NOTHING;
    SELECT bursar.usage_charge_export_json(charge, account.subject_id, payload, false)
    INTO v_result
    FROM bursar.credit_usage_charges AS charge
    JOIN bursar.credit_accounts AS account
      ON account.tenant_id = charge.tenant_id AND account.id = charge.account_id
    LEFT JOIN bursar.usage_charge_payloads AS payload
      ON payload.tenant_id = charge.tenant_id AND payload.charge_id = charge.id
     AND payload.event_at = charge.event_at
    WHERE charge.tenant_id = p_tenant AND charge.id = v_id AND charge.event_at = v_event;
    v_expected := jsonb_build_object(
        'tenant_id', p_tenant, 'charge_id', v_id, 'account_id', v_account,
        'subject_id', (p_item->>'subject_id')::uuid, 'operation', p_item->>'operation',
        'feature', p_item->>'feature', 'model', p_item->>'model', 'region', p_item->>'region',
        'measures', p_item->'measures', 'dimensions', p_item->'dimensions', 'metadata', p_item->'metadata',
        'requested', bursar.digest_numeric_text((p_item->>'requested')::numeric),
        'charged', bursar.digest_numeric_text((p_item->>'charged')::numeric),
        'allowance_covered', bursar.digest_numeric_text((p_item->>'allowance_covered')::numeric),
        'billing_disposition', p_item->>'billing_disposition',
        'catalog_revision_id', (p_item->>'catalog_revision_id')::uuid,
        'plan_id', (p_item->>'plan_id')::uuid, 'rate_card_key', p_item->>'rate_card_key',
        'pricing_snapshot', p_item->'pricing_snapshot',
        'ledger_entry_id', (p_item->>'ledger_entry_id')::uuid,
        'correction_of_charge_id', (p_item->>'correction_of_charge_id')::uuid,
        'idempotency_key', p_item->>'idempotency_key', 'request_digest', p_item->>'request_digest',
        'event_at', v_event, 'created_at', (p_item->>'created_at')::timestamptz,
        'payload_available', true
    );
    IF v_result IS DISTINCT FROM v_expected THEN
        RAISE EXCEPTION 'usage cutover item differs from retained receipt' USING ERRCODE = '55000';
    END IF;
    RETURN v_result;
END
$$;

-- Record only a digest and identity after the driver independently compares the
-- source and destination. Replays must agree; no payload is retained here.
CREATE FUNCTION bursar.verify_usage_cutover_item(
    p_tenant uuid, p_charge uuid, p_event_at timestamptz, p_digest text
)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_cutoff timestamptz;
BEGIN
    -- Finish and abort hold the exclusive tenant backend lock.
    PERFORM pg_advisory_xact_lock_shared(hashtextextended('bursar.usage.backend:' || p_tenant::text, 0));
    SELECT usage_cutover_cutoff INTO v_cutoff FROM bursar.tenants
    WHERE id = p_tenant AND status = 'active' AND usage_cutover_target IS NOT NULL;
    IF v_cutoff IS NULL OR p_charge IS NULL OR p_event_at IS NULL OR p_event_at < v_cutoff
       OR p_digest IS NULL OR p_digest !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'invalid usage cutover verification' USING ERRCODE = '22023';
    END IF;
    -- The payload's composite foreign key also proves the receipt exists.
    IF NOT EXISTS (
        SELECT 1 FROM bursar.usage_charge_payloads
        WHERE tenant_id = p_tenant AND charge_id = p_charge AND event_at = p_event_at
    ) THEN
        RAISE EXCEPTION 'verified usage record is not present in PostgreSQL' USING ERRCODE = '55000';
    END IF;
    INSERT INTO bursar.usage_backend_cutover_items(tenant_id, charge_id, event_at, digest)
    VALUES (p_tenant, p_charge, p_event_at, p_digest)
    ON CONFLICT (tenant_id, charge_id, event_at) DO NOTHING;
    IF NOT FOUND AND NOT EXISTS (
        SELECT 1 FROM bursar.usage_backend_cutover_items
        WHERE tenant_id = p_tenant AND charge_id = p_charge AND event_at = p_event_at
          AND digest = p_digest
    ) THEN
        RAISE EXCEPTION 'cutover verification digest changed' USING ERRCODE = '55000';
    END IF;
END
$$;

CREATE FUNCTION bursar.finish_usage_backend_cutover(p_tenant uuid, p_target text, p_count bigint)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_cutoff timestamptz;
    v_count bigint;
BEGIN
    IF p_tenant IS NULL OR p_target IS NULL OR p_count IS NULL OR p_count < 0 THEN
        RAISE EXCEPTION 'invalid usage cutover finish' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('bursar.usage.backend:' || p_tenant::text, 0));
    SELECT usage_cutover_cutoff INTO v_cutoff FROM bursar.tenants
    WHERE id = p_tenant AND status = 'active' AND usage_cutover_target = p_target FOR UPDATE;
    IF v_cutoff IS NULL THEN
        RAISE EXCEPTION 'requested usage cutover is not active' USING ERRCODE = '55000';
    END IF;
    SELECT count(*) INTO v_count FROM bursar.usage_backend_cutover_items WHERE tenant_id = p_tenant;
    IF v_count <> p_count OR EXISTS (
        SELECT 1 FROM bursar.credit_usage_charges AS charge
        WHERE charge.tenant_id = p_tenant AND charge.event_at >= v_cutoff
          AND NOT EXISTS (SELECT 1 FROM bursar.usage_backend_cutover_items AS verified
              WHERE verified.tenant_id = p_tenant AND verified.charge_id = charge.id
                AND verified.event_at = charge.event_at)
    ) OR EXISTS (
        SELECT 1 FROM bursar.event_outbox AS event
        WHERE event.tenant_id = p_tenant AND event.topic = 'usage.charge_recorded'
          AND event.payload->>'delivery_required' = 'true' AND event.status <> 'delivered'
    ) THEN
        RAISE EXCEPTION 'usage cutover has unverified records or pending required exports'
            USING ERRCODE = '55000';
    END IF;
    UPDATE bursar.tenants SET usage_backend = p_target,
        usage_cutover_target = NULL, usage_cutover_cutoff = NULL WHERE id = p_tenant;
    DELETE FROM bursar.usage_backend_cutover_items WHERE tenant_id = p_tenant;
END
$$;

-- ---------------------------------------------------------------------------
-- 3. Optional export projections and archive pointers
-- ---------------------------------------------------------------------------

-- Project one retained usage charge and payload for an external analytics sink.
CREATE FUNCTION bursar.export_usage_charge(p_charge_id uuid)
RETURNS jsonb
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path TO ''
AS $$
    SELECT bursar.usage_charge_export_json(charge, account.subject_id, payload, true)
    FROM bursar.credit_usage_charges AS charge
    JOIN bursar.credit_accounts AS account
      ON account.tenant_id = charge.tenant_id AND account.id = charge.account_id
    LEFT JOIN bursar.usage_charge_payloads AS payload
      ON payload.tenant_id = charge.tenant_id AND payload.charge_id = charge.id
     AND payload.event_at = charge.event_at
    WHERE charge.id = p_charge_id
$$;

-- Project one billing envelope together with any existing external archive pointer.
CREATE FUNCTION bursar.export_billing_event_payload(p_event_id uuid)
RETURNS jsonb
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path TO ''
AS $$
    SELECT jsonb_build_object(
        'tenant_id', event.tenant_id,
        'event_id', event.id,
        'subject_id', event.subject_id,
        'provider', event.provider,
        'provider_environment', event.provider_environment,
        'provider_event_id', event.provider_event_id,
        'event_type', event.event_type,
        'status', event.status,
        'received_at', event.payload_received_at,
        'completed_at', event.completed_at,
        'envelope', payload.envelope,
        'object_key', event.payload_object_key,
        'object_version', event.payload_object_version,
        'archived_at', event.payload_archived_at
    )
    FROM bursar.billing_events AS event
    LEFT JOIN bursar.billing_event_payloads AS payload
      ON payload.event_id = event.id
     AND payload.received_at = event.payload_received_at
     AND payload.tenant_id = event.tenant_id
    WHERE event.id = p_event_id
$$;

-- Record one immutable durable object identity before deleting the retained
-- PostgreSQL payload; retries must name the exact same object and version.
CREATE FUNCTION bursar.archive_billing_event_payload(
    p_event_id uuid,
    p_object_key text,
    p_object_version text DEFAULT NULL
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_event record;
BEGIN
    IF p_event_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_object_key, 2048)
       OR (
           p_object_version IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_object_version, 1024)
       )
    THEN
        RAISE EXCEPTION 'invalid billing payload archive request'
            USING ERRCODE = '22023';
    END IF;

    SELECT payload_archived_at, payload_object_key, payload_object_version, payload_received_at
    INTO v_event
    FROM bursar.billing_events
    WHERE id = p_event_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN false;
    END IF;

    IF v_event.payload_archived_at IS NOT NULL THEN
        IF v_event.payload_object_key = p_object_key
           AND v_event.payload_object_version IS NOT DISTINCT FROM
               p_object_version
        THEN
            RETURN true;
        END IF;

        RAISE EXCEPTION 'billing payload archive identity conflict'
            USING ERRCODE = '23505';
    END IF;

    UPDATE bursar.billing_events
    SET payload_archived_at = now(),
        payload_object_key = p_object_key,
        payload_object_version = p_object_version
    WHERE id = p_event_id;

    DELETE FROM bursar.billing_event_payloads
    WHERE event_id = p_event_id
      AND received_at = v_event.payload_received_at;

    RETURN true;
END
$$;

-- ---------------------------------------------------------------------------
-- 4. Bounded row and partition maintenance
-- ---------------------------------------------------------------------------

-- Tenant and operator DML uses the parent policies. The partition owner
-- also reads monthly children for pg_partman's premake horizon and checks
-- the default child for rows outside the managed range.
CREATE FUNCTION bursar.secure_tenant_partition(p_partition regclass)
RETURNS void
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_partition name;
    v_parent name;
BEGIN
    SELECT child.relname, parent.relname
    INTO v_partition, v_parent
    FROM pg_inherits AS inheritance
    JOIN pg_class AS child
      ON child.oid = inheritance.inhrelid
    JOIN pg_namespace AS child_schema
      ON child_schema.oid = child.relnamespace
    JOIN pg_class AS parent
      ON parent.oid = inheritance.inhparent
    JOIN pg_namespace AS parent_schema
      ON parent_schema.oid = parent.relnamespace
    WHERE child.oid = p_partition
      AND child_schema.nspname = 'bursar'
      AND parent_schema.nspname = 'bursar'
      AND parent.relname IN (
          'usage_charge_payloads',
          'billing_event_payloads'
      );

    IF NOT FOUND THEN
        RAISE EXCEPTION 'invalid tenant partition'
            USING ERRCODE = '22023';
    END IF;

    EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY', p_partition);
    EXECUTE format('ALTER TABLE %s FORCE ROW LEVEL SECURITY', p_partition);
    EXECUTE format(
        'REVOKE ALL ON TABLE %s FROM PUBLIC, bursar_runtime, bursar_operator_runtime, bursar_client, bursar_operator',
        p_partition
    );
    EXECUTE format(
        'COMMENT ON TABLE %s IS %L',
        p_partition,
        format(
            'pg_partman-managed child of bursar.%I; direct access is denied.',
            v_parent
        )
    );

    EXECUTE format('DROP POLICY IF EXISTS partition_owner_read ON %s', p_partition);
    EXECUTE format(
        'CREATE POLICY partition_owner_read ON %s FOR SELECT TO bursar_partition_runtime USING (TRUE)',
        p_partition
    );
END
$$;

-- Run pg_partman creation and retention for one allow-listed payload parent
-- under an advisory lock and operator-configured lock timeout.
CREATE FUNCTION bursar.run_storage_partition_maintenance(
    p_parent_table text,
    p_now timestamptz DEFAULT now()
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
SET timezone TO 'UTC'
AS $$
DECLARE
    v_settings record;
    v_parent regclass;
    v_parent_name text;
    v_retention interval;
    v_partitions_before integer := 0;
    v_partitions_after_create integer := 0;
    v_partitions_created integer := 0;
    v_partitions_dropped integer := 0;
    v_lock_timeouts integer := 0;
    v_previous_lock_timeout text;
    v_partition regclass;
    v_default_partition regclass;
    v_default_has_rows boolean := false;
BEGIN
    IF p_parent_table IS NULL
       OR p_parent_table NOT IN (
        'usage_charge_payloads',
        'billing_event_payloads'
    )
       OR pg_catalog.isfinite(p_now) IS NOT TRUE
    THEN
        RAISE EXCEPTION 'invalid storage partition maintenance request'
            USING ERRCODE = '22023';
    END IF;

    IF NOT pg_try_advisory_xact_lock(
        hashtextextended(
            'bursar.storage.partition.' || p_parent_table,
            0
        )
    ) THEN
        RETURN jsonb_build_object('status', 'busy');
    END IF;

    PERFORM pg_advisory_xact_lock_shared(hashtextextended('bursar.usage.cutover.retention', 0));
    v_parent_name := format('bursar.%I', p_parent_table);
    v_parent := v_parent_name::regclass;

    IF NOT EXISTS (
        SELECT 1
        FROM partman.part_config AS config
        WHERE config.parent_table = v_parent_name
          AND config.control = CASE p_parent_table
              WHEN 'usage_charge_payloads' THEN 'event_at'
              WHEN 'billing_event_payloads' THEN 'received_at'
          END
          AND config.partition_interval::interval = interval '1 month'
          AND config.partition_type = 'range'
          AND config.premake = 4
          AND config.automatic_maintenance = 'off'
          AND config.retention IS NULL
          AND config.retention_schema IS NULL
          AND NOT config.retention_keep_table
          AND NOT config.retention_keep_index
          AND config.infinite_time_partitions
          AND config.ignore_default_data
          AND NOT config.inherit_privileges
          AND NOT config.jobmon
    ) THEN
        RAISE EXCEPTION 'pg_partman storage configuration drift for %',
            v_parent_name
            USING ERRCODE = '55000';
    END IF;

    SELECT usage_payload_retention_days, billing_payload_retention_days, maintenance_lock_timeout_ms
    INTO STRICT v_settings
    FROM bursar.storage_settings
    WHERE singleton;

    v_retention := make_interval(
        days => CASE p_parent_table
            WHEN 'usage_charge_payloads'
                THEN v_settings.usage_payload_retention_days
            WHEN 'billing_event_payloads'
                THEN v_settings.billing_payload_retention_days
        END
    );

    SELECT count(*)::integer
    INTO v_partitions_before
    FROM pg_inherits AS inheritance
    JOIN pg_class AS child
      ON child.oid = inheritance.inhrelid
    WHERE inheritance.inhparent = v_parent
      AND pg_get_expr(child.relpartbound, child.oid) <> 'DEFAULT';

    IF p_parent_table = 'usage_charge_payloads' THEN
        SELECT greatest(v_retention, p_now - min(usage_cutover_cutoff))
        INTO v_retention FROM bursar.tenants
        WHERE usage_cutover_target IS NOT NULL;
    END IF;

    v_previous_lock_timeout := current_setting('lock_timeout');
    PERFORM set_config(
        'lock_timeout',
        v_settings.maintenance_lock_timeout_ms::text || 'ms',
        true
    );

    -- pg_partman pre-creates the configured horizon. Retention remains an
    -- explicit second call so p_now is deterministic and Bursar's settings
    -- remain the single public policy surface.
    BEGIN
        PERFORM partman.run_maintenance(
            v_parent_name,
            false,
            false
        );
    EXCEPTION
        WHEN OTHERS THEN
            -- pg_partman 5.3 re-raises lock_not_available as P0001 while
            -- preserving PostgreSQL's exact message. Do not hide any other
            -- extension failure.
            IF SQLSTATE = '55P03'
               OR (
                   SQLSTATE = 'P0001'
                   AND SQLERRM LIKE 'canceling statement due to lock timeout%'
               )
            THEN
                v_lock_timeouts := v_lock_timeouts + 1;
            ELSE
                RAISE;
            END IF;
    END;

    SELECT count(*)::integer
    INTO v_partitions_after_create
    FROM pg_inherits AS inheritance
    JOIN pg_class AS child
      ON child.oid = inheritance.inhrelid
    WHERE inheritance.inhparent = v_parent
      AND pg_get_expr(child.relpartbound, child.oid) <> 'DEFAULT';

    v_partitions_created := greatest(
        v_partitions_after_create - v_partitions_before,
        0
    );

    BEGIN
        SELECT partman.drop_partition_time(
            v_parent_name,
            v_retention,
            false,
            false,
            NULL,
            p_now
        )
        INTO v_partitions_dropped;
    EXCEPTION
        WHEN OTHERS THEN
            IF SQLSTATE = '55P03'
               OR (
                   SQLSTATE = 'P0001'
                   AND SQLERRM LIKE 'canceling statement due to lock timeout%'
               )
            THEN
                v_lock_timeouts := v_lock_timeouts + 1;
            ELSE
                RAISE;
            END IF;
    END;

    -- pg_partman does not set up Bursar's private read policy. Never
    -- commit a newly visible child unless the hardener succeeds.
    FOR v_partition IN
        SELECT child.oid::regclass
        FROM pg_inherits AS inheritance
        JOIN pg_class AS child
          ON child.oid = inheritance.inhrelid
        WHERE inheritance.inhparent = v_parent
          AND (
              NOT child.relrowsecurity
              OR NOT child.relforcerowsecurity
              OR NOT EXISTS (
                  SELECT 1
                  FROM pg_policy AS policy
                  WHERE policy.polrelid = child.oid
                    AND policy.polname = 'partition_owner_read'
                    AND policy.polroles = ARRAY['bursar_partition_runtime'::regrole::oid]
              )
          )
        ORDER BY child.oid
    LOOP
        PERFORM bursar.secure_tenant_partition(v_partition);
    END LOOP;

    SELECT child.oid::regclass
    INTO v_default_partition
    FROM pg_inherits AS inheritance
    JOIN pg_class AS child
      ON child.oid = inheritance.inhrelid
    WHERE inheritance.inhparent = v_parent
      AND pg_get_expr(child.relpartbound, child.oid) = 'DEFAULT';

    IF v_default_partition IS NOT NULL THEN
        EXECUTE format(
            'SELECT EXISTS (SELECT 1 FROM %s LIMIT 1)',
            v_default_partition
        )
        INTO v_default_has_rows;
    END IF;

    PERFORM set_config('lock_timeout', v_previous_lock_timeout, true);

    RETURN jsonb_build_object(
        'status', 'completed',
        'parent_table', p_parent_table,
        'partitions_created', v_partitions_created,
        'partitions_dropped', v_partitions_dropped,
        'partition_lock_timeouts', v_lock_timeouts,
        'default_partition_has_rows', v_default_has_rows,
        'has_more', v_default_has_rows OR v_lock_timeouts > 0
    );
EXCEPTION
    WHEN OTHERS THEN
        IF v_previous_lock_timeout IS NOT NULL THEN
            PERFORM set_config(
                'lock_timeout',
                v_previous_lock_timeout,
                true
            );
        END IF;
        RAISE;
END
$$;

-- Perform one bounded retention/compaction pass across hot payloads, quota state,
-- terminal leases, rollups, and retention-eligible outbox rows without partition DDL.
CREATE FUNCTION bursar.run_storage_maintenance(
    p_now timestamptz DEFAULT now(),
    p_only_if_due boolean DEFAULT FALSE
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
SET TimeZone TO 'UTC'
AS $$
DECLARE
    v_settings bursar.storage_settings;
    v_last_run timestamptz;
    v_next_run timestamptz;
    v_usage_cutoff timestamptz;
    v_billing_cutoff timestamptz;
    v_usage_payloads integer := 0;
    v_record_only_usage integer := 0;
    v_billing_payloads integer := 0;
    v_quota_events integer := 0;
    v_quota_notifications integer := 0;
    v_terminal_leases integer := 0;
    v_rollups integer := 0;
    v_rollup_contributions integer := 0;
    v_outbox integer := 0;
    v_outbox_hard_limit integer := 0;
    v_outbox_remaining integer := 0;
    v_has_more boolean := false;
BEGIN
    IF pg_catalog.isfinite(p_now) IS NOT TRUE THEN
        RAISE EXCEPTION 'maintenance timestamp is required'
            USING ERRCODE = '22023';
    END IF;

    IF p_only_if_due IS NULL THEN
        RAISE EXCEPTION 'maintenance mode is required' USING ERRCODE = '22023';
    END IF;

    IF NOT pg_try_advisory_xact_lock(
        hashtextextended('bursar.storage.maintenance', 0)
    ) THEN
        RETURN jsonb_build_object('status', 'busy');
    END IF;

    -- Only this lock holder can advance last_maintenance_at. Skip early before
    -- taking the cutover lock or locking the settings row for a retention pass.
    IF p_only_if_due THEN
        SELECT last_maintenance_at,
               last_maintenance_at + make_interval(secs => maintenance_interval_seconds)
        INTO v_last_run, v_next_run
        FROM bursar.storage_settings
        WHERE singleton;

        IF p_now < v_next_run THEN
            RETURN jsonb_build_object(
                'status', 'not_due',
                'last_maintenance_at', v_last_run,
                'next_maintenance_at', v_next_run
            );
        END IF;
    END IF;

    PERFORM pg_advisory_xact_lock_shared(hashtextextended('bursar.usage.cutover.retention', 0));
    SELECT *
    INTO v_settings
    FROM bursar.storage_settings
    WHERE singleton
    FOR UPDATE;

    v_usage_cutoff :=
        p_now - make_interval(
            days => v_settings.usage_payload_retention_days
        );
    v_billing_cutoff :=
        p_now - make_interval(
            days => v_settings.billing_payload_retention_days
        );

    PERFORM set_config('bursar.mutation_context', 'internal', true);

    -- Whole months are retired separately by partition maintenance.
    WITH candidates AS MATERIALIZED (
        SELECT payload.event_at, payload.charge_id
        FROM bursar.usage_charge_payloads AS payload
        WHERE payload.event_at < v_usage_cutoff
          AND NOT EXISTS (SELECT 1 FROM bursar.tenants AS tenant
              WHERE tenant.id = payload.tenant_id AND tenant.usage_cutover_target IS NOT NULL)
        ORDER BY payload.event_at, payload.charge_id
        LIMIT v_settings.maintenance_batch_size
        FOR UPDATE SKIP LOCKED
    )
    DELETE FROM bursar.usage_charge_payloads AS payload
    USING candidates
    WHERE payload.event_at = candidates.event_at
      AND payload.charge_id = candidates.charge_id;
    GET DIAGNOSTICS v_usage_payloads = ROW_COUNT;

    -- Billable receipts are permanent accounting evidence. Record-only
    -- workflow telemetry uses the same retention horizon as its detail
    -- payload and is removed in bounded batches.
    WITH candidates AS MATERIALIZED (
        SELECT charge.event_at, charge.id
        FROM bursar.credit_usage_charges AS charge
        WHERE charge.billing_disposition = 'record_only'
          AND charge.event_at < v_usage_cutoff
          AND NOT EXISTS (SELECT 1 FROM bursar.tenants AS tenant
              WHERE tenant.id = charge.tenant_id AND tenant.usage_cutover_target IS NOT NULL)
        ORDER BY charge.event_at, charge.id
        LIMIT v_settings.maintenance_batch_size
        FOR UPDATE SKIP LOCKED
    )
    DELETE FROM bursar.credit_usage_charges AS charge
    USING candidates
    WHERE charge.event_at = candidates.event_at
      AND charge.id = candidates.id;
    GET DIAGNOSTICS v_record_only_usage = ROW_COUNT;

    WITH candidates AS MATERIALIZED (
        SELECT payload.received_at, payload.event_id
        FROM bursar.billing_event_payloads AS payload
        WHERE payload.received_at < v_billing_cutoff
        ORDER BY payload.received_at, payload.event_id
        LIMIT v_settings.maintenance_batch_size
        FOR UPDATE SKIP LOCKED
    )
    DELETE FROM bursar.billing_event_payloads AS payload
    USING candidates
    WHERE payload.received_at = candidates.received_at
      AND payload.event_id = candidates.event_id;
    GET DIAGNOSTICS v_billing_payloads = ROW_COUNT;

    WITH candidates AS MATERIALIZED (
        SELECT event.id
        FROM bursar.quota_events AS event
        WHERE event.created_at
              < p_now - make_interval(
                  days => v_settings.quota_notification_retention_days
              )
        ORDER BY event.created_at, event.id
        LIMIT v_settings.maintenance_batch_size
        FOR UPDATE SKIP LOCKED
    )
    DELETE FROM bursar.quota_events AS event
    USING candidates
    WHERE event.id = candidates.id;
    GET DIAGNOSTICS v_quota_notifications = ROW_COUNT;

    -- Skip originals with corrections until the next pass. Ordering strictly
    -- by the expiry index avoids sorting the entire backlog for each batch.
    WITH candidates AS MATERIALIZED (
        SELECT event.tenant_id, event.id
        FROM bursar.quota_usage_events AS event
        WHERE event.event_at
              < p_now - make_interval(
                  days => v_settings.quota_event_retention_days
              )
          AND (
              event.correction_of_event_id IS NOT NULL
              OR NOT EXISTS (
                  SELECT 1
                  FROM bursar.quota_usage_events AS correction
                  WHERE correction.tenant_id = event.tenant_id
                    AND correction.correction_of_event_id = event.id
              )
          )
        ORDER BY event.event_at, event.id
        LIMIT v_settings.maintenance_batch_size
        FOR UPDATE SKIP LOCKED
    )
    DELETE FROM bursar.quota_usage_events AS event
    USING candidates
    WHERE event.tenant_id = candidates.tenant_id AND event.id = candidates.id;
    GET DIAGNOSTICS v_quota_events = ROW_COUNT;

    WITH candidates AS MATERIALIZED (
        SELECT lease.tenant_id, lease.id
        FROM bursar.credit_leases AS lease
        WHERE lease.status IN ('settled', 'released', 'expired')
          AND lease.updated_at
              < p_now - make_interval(
                  days =>
                      v_settings.terminal_lease_payload_retention_days
              )
          AND (
              lease.dimensions <> '{}'::jsonb
              OR lease.metadata <> '{}'::jsonb
          )
        ORDER BY lease.updated_at, lease.id
        LIMIT v_settings.maintenance_batch_size
        FOR UPDATE SKIP LOCKED
    )
    UPDATE bursar.credit_leases AS lease
    SET dimensions = '{}'::jsonb,
        metadata = '{}'::jsonb
    FROM candidates
    WHERE lease.tenant_id = candidates.tenant_id AND lease.id = candidates.id;
    GET DIAGNOSTICS v_terminal_leases = ROW_COUNT;

    WITH candidates AS MATERIALIZED (
        SELECT
            rollup.usage_day,
            rollup.account_id,
            rollup.model_key,
            rollup.rollup_shard
        FROM bursar.usage_daily_rollups AS rollup
        WHERE rollup.usage_day
              < (
                  p_now - make_interval(
                      days => v_settings.usage_rollup_retention_days
                  )
              )::date
          AND NOT EXISTS (SELECT 1 FROM bursar.tenants AS tenant
              WHERE tenant.id = rollup.tenant_id AND tenant.usage_cutover_target IS NOT NULL)
        ORDER BY
            rollup.usage_day,
            rollup.account_id,
            rollup.model_key,
            rollup.rollup_shard
        LIMIT v_settings.maintenance_batch_size
        FOR UPDATE SKIP LOCKED
    )
    DELETE FROM bursar.usage_daily_rollups AS rollup
    USING candidates
    WHERE rollup.usage_day = candidates.usage_day
      AND rollup.account_id = candidates.account_id
      AND rollup.model_key = candidates.model_key
      AND rollup.rollup_shard = candidates.rollup_shard;
    GET DIAGNOSTICS v_rollups = ROW_COUNT;

    WITH candidates AS MATERIALIZED (
        SELECT tenant_id, charge_id, event_at
        FROM bursar.usage_rollup_contributions AS marker
        WHERE event_at < (((p_now - make_interval(
            days => v_settings.usage_rollup_retention_days
        ))::date)::timestamp AT TIME ZONE 'UTC')
          AND NOT EXISTS (SELECT 1 FROM bursar.tenants AS tenant
              WHERE tenant.id = marker.tenant_id AND tenant.usage_cutover_target IS NOT NULL)
        ORDER BY event_at, tenant_id, charge_id
        LIMIT v_settings.maintenance_batch_size
        FOR UPDATE SKIP LOCKED
    )
    DELETE FROM bursar.usage_rollup_contributions AS marker
    USING candidates
    WHERE marker.tenant_id = candidates.tenant_id AND marker.charge_id = candidates.charge_id
      AND marker.event_at = candidates.event_at;
    GET DIAGNOSTICS v_rollup_contributions = ROW_COUNT;

    -- Undelivered payloads are retained for replay. Operators explicitly
    -- abandon dead letters after confirming the external archive is complete;
    -- automatic retention must not silently destroy the only external copy.
    WITH candidates AS MATERIALIZED (
        SELECT outbox.id
        FROM bursar.event_outbox AS outbox
        WHERE (
                outbox.status = 'delivered'
                OR outbox.payload->>'delivery_required' IS DISTINCT FROM 'true'
              )
          AND outbox.created_at
              < p_now - make_interval(
                  days => v_settings.outbox_max_retention_days
              )
        ORDER BY outbox.created_at, outbox.id
        LIMIT v_settings.maintenance_batch_size
        FOR UPDATE SKIP LOCKED
    )
    DELETE FROM bursar.event_outbox AS outbox
    USING candidates
    WHERE outbox.id = candidates.id;
    GET DIAGNOSTICS v_outbox_hard_limit = ROW_COUNT;

    v_outbox_remaining :=
        v_settings.maintenance_batch_size - v_outbox_hard_limit;

    WITH candidates AS MATERIALIZED (
        SELECT outbox.id
        FROM bursar.event_outbox AS outbox
        WHERE outbox.status = 'delivered'
          AND outbox.delivered_at
              < p_now - make_interval(
                  days => v_settings.outbox_delivered_retention_days
              )
        ORDER BY outbox.delivered_at, outbox.id
        LIMIT v_outbox_remaining
        FOR UPDATE SKIP LOCKED
    )
    DELETE FROM bursar.event_outbox AS outbox
    USING candidates
    WHERE outbox.id = candidates.id;
    GET DIAGNOSTICS v_outbox = ROW_COUNT;
    v_outbox := v_outbox + v_outbox_hard_limit;

    -- Equality is a conservative backlog signal. It can cause one harmless
    -- extra pass when a table had exactly one full batch.
    v_has_more := v_settings.maintenance_batch_size IN (
        v_usage_payloads, v_record_only_usage, v_billing_payloads,
        v_quota_events, v_quota_notifications, v_terminal_leases,
        v_rollups, v_rollup_contributions, v_outbox
    );

    UPDATE bursar.storage_settings
    SET last_maintenance_at = p_now, updated_at = now()
    WHERE singleton;

    RETURN jsonb_build_object(
        'status', 'completed',
        'batch_size', v_settings.maintenance_batch_size,
        'has_more', v_has_more,
        'usage_payloads_purged', v_usage_payloads,
        'record_only_usage_purged', v_record_only_usage,
        'billing_payloads_purged', v_billing_payloads,
        'quota_usage_events_purged', v_quota_events,
        'quota_notifications_purged', v_quota_notifications,
        'terminal_leases_compacted', v_terminal_leases,
        'usage_rollups_purged', v_rollups,
        'outbox_events_purged', v_outbox
    );
END
$$;

-- Run each tenant task in a savepoint so a bad batch does not block the rest.
CREATE FUNCTION bursar.run_tenant_maintenance(p_limit integer DEFAULT 100)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_tenant uuid := bursar.require_tenant_id();
    v_step text;
    v_done integer;
    v_seen integer;
    v_subscription record;
    v_counts jsonb := jsonb_build_object(
        'expired_leases', 0, 'expired_credits', 0, 'plan_changes', 0,
        'grace_periods', 0, 'rows_purged', 0, 'partitions_created', 0, 'partitions_dropped', 0
    );
    v_more boolean := false;
    v_step_more boolean;
    v_errors jsonb := '[]'::jsonb;
BEGIN
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 1000 THEN
        RAISE EXCEPTION 'invalid maintenance limit' USING ERRCODE = '22023';
    END IF;

    FOREACH v_step IN ARRAY ARRAY[
        'expired_leases', 'expired_credits', 'plan_changes', 'grace_periods'
    ] LOOP
        v_done := 0;
        v_seen := 0;
        v_step_more := false;
        BEGIN
            CASE v_step
                WHEN 'expired_leases' THEN
                    SELECT expired INTO v_done FROM bursar.expire_leases(p_limit);
                WHEN 'expired_credits' THEN
                    SELECT expired_count INTO v_done
                    FROM bursar.sweep_expired_lots(p_limit, NULL, false);
                WHEN 'plan_changes' THEN
                    v_done := bursar.apply_due_plan_assignment_changes(p_limit);
                    -- The count excludes canceled or failed changes.
                    v_step_more := EXISTS (
                        SELECT 1 FROM bursar.plan_assignment_changes
                        WHERE state = 'scheduled' AND effective_at <= now()
                    );
                WHEN 'grace_periods' THEN
                    FOR v_subscription IN
                        SELECT * FROM bursar.list_expired_grace_subscriptions(now(), p_limit)
                    LOOP
                        v_seen := v_seen + 1;
                        IF bursar.expire_subscription_grace_period(
                            v_subscription.subject_id, v_subscription.id,
                            v_subscription.grace_ends_at, now()
                        ) THEN
                            v_done := v_done + 1;
                        END IF;
                    END LOOP;
                    v_step_more := v_seen = p_limit;
            END CASE;
            v_counts := v_counts || jsonb_build_object(v_step, v_done);
            v_more := v_more OR v_done = p_limit OR v_step_more;
        EXCEPTION WHEN OTHERS THEN
            RAISE WARNING 'bursar maintenance tenant=% step=% code=% message=%',
                v_tenant, v_step, SQLSTATE, SQLERRM;
            v_errors := v_errors || jsonb_build_array(
                jsonb_build_object('tenant_id', v_tenant, 'step', v_step, 'code', SQLSTATE)
            );
        END;
    END LOOP;

    RETURN jsonb_build_object(
        'status', CASE WHEN jsonb_array_length(v_errors) > 0 THEN 'partial' ELSE 'completed' END,
        'has_more', v_more,
        'counts', v_counts,
        'errors', v_errors
    );
END
$$;

-- Cross-tenant orchestration has no direct access to tenant accounting tables.
CREATE FUNCTION bursar.run_maintenance(p_limit integer DEFAULT 100)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_tenant record;
    v_step text;
    v_result jsonb;
    v_counts jsonb := jsonb_build_object(
        'expired_leases', 0, 'expired_credits', 0, 'plan_changes', 0,
        'grace_periods', 0, 'rows_purged', 0, 'partitions_created', 0, 'partitions_dropped', 0
    );
    v_errors jsonb := '[]'::jsonb;
    v_more boolean := false;
    v_partitions_ok boolean := true;
    v_partitions_due boolean;
BEGIN
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 1000 THEN
        RAISE EXCEPTION 'invalid maintenance limit' USING ERRCODE = '22023';
    END IF;
    IF NOT pg_try_advisory_xact_lock(hashtextextended('bursar.maintenance', 0)) THEN
        RETURN jsonb_build_object('status', 'busy');
    END IF;

    -- Tenant maintenance catches the errors of its own steps.
    FOR v_tenant IN
        SELECT id, provider_environment FROM bursar.tenants WHERE status = 'active'
        ORDER BY id
    LOOP
        PERFORM set_config('bursar.tenant_id', v_tenant.id::text, true);
        PERFORM set_config('bursar.provider_environment', v_tenant.provider_environment, true);
        v_result := bursar.run_tenant_maintenance(p_limit);
        SELECT jsonb_object_agg(
            count_item.key,
            count_item.value::integer + (v_result -> 'counts' ->> count_item.key)::integer
        )
        INTO v_counts FROM jsonb_each_text(v_counts) AS count_item;
        v_more := v_more OR (v_result ->> 'has_more')::boolean;
        v_errors := v_errors || (v_result -> 'errors');
    END LOOP;
    PERFORM set_config('bursar.tenant_id', '', true);
    PERFORM set_config('bursar.provider_environment', '', true);

    SELECT last_partition_maintenance_at IS NULL
        OR last_partition_maintenance_at <= now() - interval '1 day'
    INTO STRICT v_partitions_due
    FROM bursar.storage_settings WHERE singleton;

    FOREACH v_step IN ARRAY ARRAY['storage', 'usage_charge_payloads', 'billing_event_payloads'] LOOP
        CONTINUE WHEN v_step <> 'storage' AND NOT v_partitions_due;
        BEGIN
            v_result := CASE v_step
                WHEN 'storage' THEN bursar.run_storage_maintenance(now(), true)
                ELSE bursar.run_storage_partition_maintenance(v_step, now())
            END;
            IF v_result ->> 'status' = 'busy' THEN
                v_more := true;
                v_partitions_ok := false;
            ELSIF v_result ->> 'status' = 'completed' THEN
                IF v_step = 'storage' THEN
                    v_counts := v_counts || jsonb_build_object(
                        'rows_purged', (v_counts ->> 'rows_purged')::integer + COALESCE((
                            SELECT sum(value::integer) FROM jsonb_each_text(v_result)
                            WHERE key ~ '_purged$'
                        ), 0)
                    );
                ELSE
                    v_counts := v_counts || jsonb_build_object(
                        'partitions_created', (v_counts ->> 'partitions_created')::integer
                            + (v_result ->> 'partitions_created')::integer,
                        'partitions_dropped', (v_counts ->> 'partitions_dropped')::integer
                            + (v_result ->> 'partitions_dropped')::integer
                    );
                    IF (v_result ->> 'partition_lock_timeouts')::integer > 0 THEN
                        v_partitions_ok := false;
                        RAISE WARNING 'bursar maintenance tenant=% step=% code=% message=%',
                            NULL, v_step, '55P03', 'partition lock timeout';
                        v_errors := v_errors || jsonb_build_array(
                            jsonb_build_object('tenant_id', NULL, 'step', v_step, 'code', '55P03')
                        );
                    END IF;
                END IF;
                v_more := v_more OR (v_result ->> 'has_more')::boolean;
            END IF;
        EXCEPTION WHEN OTHERS THEN
            IF v_step <> 'storage' THEN
                v_partitions_ok := false;
            END IF;
            RAISE WARNING 'bursar maintenance tenant=% step=% code=% message=%',
                NULL, v_step, SQLSTATE, SQLERRM;
            v_errors := v_errors || jsonb_build_array(
                jsonb_build_object('tenant_id', NULL, 'step', v_step, 'code', SQLSTATE)
            );
        END;
    END LOOP;

    IF v_partitions_due AND v_partitions_ok THEN
        UPDATE bursar.storage_settings SET last_partition_maintenance_at = now() WHERE singleton;
    END IF;
    RETURN jsonb_build_object(
        'status', CASE WHEN jsonb_array_length(v_errors) > 0 THEN 'partial' ELSE 'completed' END,
        'has_more', v_more, 'counts', v_counts, 'errors', v_errors
    );
END
$$;

-- ---------------------------------------------------------------------------
-- 5. pg_partman registration and catalog comments
-- ---------------------------------------------------------------------------

-- Register the two native partitioned parents with pg_partman. Version 5.4
-- renamed create_parent() to create_partition(); the named arguments used by
-- Bursar are otherwise common to the audited 5.x APIs.
DO $$
DECLARE
    v_partition_set record;
    v_create_function text;
    v_created boolean;
    v_start_partition text := to_char(
        date_trunc('month', transaction_timestamp() AT TIME ZONE 'UTC'),
        'YYYY-MM-DD HH24:MI:SS'
    );
BEGIN
    PERFORM set_config('TimeZone', 'UTC', true);

    SELECT CASE
        WHEN EXISTS (
            SELECT 1
            FROM pg_proc AS function_info
            JOIN pg_namespace AS namespace_info
              ON namespace_info.oid = function_info.pronamespace
            WHERE namespace_info.nspname = 'partman'
              AND function_info.proname = 'create_partition'
        ) THEN 'create_partition'
        WHEN EXISTS (
            SELECT 1
            FROM pg_proc AS function_info
            JOIN pg_namespace AS namespace_info
              ON namespace_info.oid = function_info.pronamespace
            WHERE namespace_info.nspname = 'partman'
              AND function_info.proname = 'create_parent'
        ) THEN 'create_parent'
    END
    INTO v_create_function;

    IF v_create_function IS NULL THEN
        RAISE EXCEPTION 'unsupported pg_partman 5.x creation API'
            USING ERRCODE = '0A000';
    END IF;

    FOR v_partition_set IN
        SELECT *
        FROM (
            VALUES
                ('bursar.usage_charge_payloads', 'event_at'),
                ('bursar.billing_event_payloads', 'received_at')
        ) AS partition_set(parent_table, control_column)
    LOOP
        IF NOT EXISTS (
            SELECT 1
            FROM partman.part_config AS config
            WHERE config.parent_table = v_partition_set.parent_table
        ) THEN
            EXECUTE format(
                'SELECT partman.%I('
                'p_parent_table := $1, '
                'p_control := $2, '
                'p_interval := ''1 month'', '
                'p_type := ''range'', '
                'p_premake := 4, '
                'p_start_partition := $3, '
                'p_default_table := true, '
                'p_automatic_maintenance := ''off'', '
                'p_jobmon := false, '
                'p_date_trunc_interval := ''month'''
                ')',
                v_create_function
            )
            INTO v_created
            USING
                v_partition_set.parent_table,
                v_partition_set.control_column,
                v_start_partition;

            IF NOT COALESCE(v_created, false) THEN
                RAISE EXCEPTION 'pg_partman did not create initial partitions for %',
                    v_partition_set.parent_table
                    USING ERRCODE = '55000';
            END IF;
        END IF;

        UPDATE partman.part_config
        SET premake = 4,
            automatic_maintenance = 'off',
            retention = NULL,
            retention_schema = NULL,
            retention_keep_table = false,
            retention_keep_index = false,
            infinite_time_partitions = true,
            ignore_default_data = true,
            inherit_privileges = false,
            jobmon = false
        WHERE parent_table = v_partition_set.parent_table
          AND control = v_partition_set.control_column
          AND partition_interval::interval = interval '1 month'
          AND partition_type = 'range';

        IF NOT FOUND THEN
            RAISE EXCEPTION 'pg_partman storage configuration drift for %',
                v_partition_set.parent_table
                USING ERRCODE = '55000';
        END IF;

        IF NOT EXISTS (
            SELECT 1
            FROM pg_inherits AS inheritance
            JOIN pg_class AS child
              ON child.oid = inheritance.inhrelid
            WHERE inheritance.inhparent =
                v_partition_set.parent_table::regclass
              AND pg_get_expr(child.relpartbound, child.oid) <> 'DEFAULT'
              AND to_char(
                  date_trunc(
                      'month',
                      transaction_timestamp() AT TIME ZONE 'UTC'
                  ),
                  'YYYYMMDD'
              ) = substring(child.relname FROM '_p([0-9]{8})$')
        ) OR NOT EXISTS (
            SELECT 1
            FROM pg_inherits AS inheritance
            JOIN pg_class AS child
              ON child.oid = inheritance.inhrelid
            WHERE inheritance.inhparent =
                v_partition_set.parent_table::regclass
              AND pg_get_expr(child.relpartbound, child.oid) = 'DEFAULT'
        ) THEN
            RAISE EXCEPTION 'pg_partman initial partition coverage missing for %',
                v_partition_set.parent_table
                USING ERRCODE = '55000';
        END IF;

        IF (
            SELECT count(*)
            FROM pg_inherits AS inheritance
            JOIN pg_class AS child
              ON child.oid = inheritance.inhrelid
            WHERE inheritance.inhparent =
                v_partition_set.parent_table::regclass
              AND pg_get_expr(child.relpartbound, child.oid) <> 'DEFAULT'
              AND substring(child.relname FROM '_p([0-9]{8})$') >=
                  to_char(
                      date_trunc(
                          'month',
                          transaction_timestamp() AT TIME ZONE 'UTC'
                      ),
                      'YYYYMMDD'
                  )
        ) < 5 THEN
            RAISE EXCEPTION 'pg_partman premake horizon missing for %',
                v_partition_set.parent_table
                USING ERRCODE = '55000';
        END IF;
    END LOOP;
END
$$;

-- Catalog the retention, lease, export, and maintenance surface for operators.
COMMENT ON FUNCTION bursar.configure_storage(
    integer, integer, integer, integer, integer, integer,
    integer, integer, integer, integer, integer, integer,
    integer, integer
)
IS 'Configure bounded PostgreSQL event retention and maintenance work budgets while preserving quota correctness.';
COMMENT ON FUNCTION bursar.claim_outbox_events(integer, integer, text [], uuid)
IS 'Claim a bounded global batch or restrict it to the active, bound tenant.';
COMMENT ON FUNCTION bursar.claim_tenant_outbox_events(
    uuid, integer, integer, text []
)
IS 'Claim a bounded outbox batch for one active tenant.';
COMMENT ON FUNCTION bursar.renew_tenant_outbox_claim(
    uuid, bigint, uuid, integer
)
IS 'Extends one active outbox claim within the caller tenant context.';
COMMENT ON FUNCTION bursar.complete_tenant_outbox_event(uuid, bigint, uuid)
IS 'Acknowledges one delivered outbox event within the caller tenant context.';
COMMENT ON FUNCTION bursar.fail_tenant_outbox_event(
    uuid, bigint, uuid, text, integer, integer
)
IS 'Retries or dead-letters one claimed event within the caller tenant context.';
COMMENT ON FUNCTION bursar.require_outbox_tenant(uuid) IS
'Assert that an explicit outbox tenant matches the transaction or raise 42501.';
COMMENT ON VIEW bursar.outbox_stats IS
'One row of delivery counts for the bound tenant, including an empty queue.';
COMMENT ON FUNCTION bursar.requeue_outbox_dead_letter(uuid, bigint)
IS 'Resets one dead letter for bounded redelivery within the caller tenant context.';
COMMENT ON FUNCTION bursar.export_usage_charge(uuid)
IS 'Return one usage charge projection for an external analytics sink.';
COMMENT ON FUNCTION bursar.export_billing_event_payload(uuid)
IS 'Return one billing event envelope and its current archive pointer.';
COMMENT ON FUNCTION bursar.complete_outbox_event(bigint, uuid, uuid)
IS 'Acknowledge one claimed outbox event as delivered.';
COMMENT ON FUNCTION bursar.archive_billing_event_payload(
    uuid, text, text
)
IS 'Record an external webhook-envelope object and purge its PostgreSQL payload.';
COMMENT ON FUNCTION bursar.fail_outbox_event(bigint, uuid, text, integer, integer, uuid)
IS 'Release or dead-letter a live claim using only an Operation:Code diagnostic.';
COMMENT ON FUNCTION bursar.secure_tenant_partition(regclass)
IS 'Deny direct child access except for the partition owner read probe.';
COMMENT ON FUNCTION bursar.run_storage_partition_maintenance(
    text, timestamptz
)
IS 'Run pg_partman creation and retention for one Bursar payload partition set.';
COMMENT ON FUNCTION bursar.run_storage_maintenance(timestamptz, boolean)
IS 'Perform one bounded row-retention pass, including record-only usage telemetry, without partition DDL.';
COMMENT ON FUNCTION bursar.run_tenant_maintenance(integer)
IS 'Run one bounded pass of time-based work for the bound tenant.';
COMMENT ON FUNCTION bursar.run_maintenance(integer)
IS 'Run tenant, retention and daily partition maintenance for all active tenants.';

COMMENT ON FUNCTION bursar.begin_usage_backend_cutover(uuid, text, timestamptz) IS
'Starts or resumes a paused cutover and returns its source backend, target, and original cutoff.';
COMMENT ON FUNCTION bursar.abort_usage_backend_cutover(uuid) IS
'Aborts a tenant usage cutover and retains its original backend.';

COMMENT ON FUNCTION bursar.list_usage_cutover_postgres(uuid, timestamptz, uuid, integer) IS
'Pages the retained PostgreSQL source for an active tenant usage cutover.';

COMMENT ON FUNCTION bursar.import_usage_cutover_item(uuid, jsonb) IS
'Restores and verifies one retained ClickHouse usage record during a cutover.';

COMMENT ON FUNCTION bursar.verify_usage_cutover_item(uuid, uuid, timestamptz, text) IS
'Records a verified usage identity and digest during a tenant cutover.';
COMMENT ON FUNCTION bursar.finish_usage_backend_cutover(uuid, text, bigint) IS
'Completes a verified, fully drained tenant usage backend cutover.';

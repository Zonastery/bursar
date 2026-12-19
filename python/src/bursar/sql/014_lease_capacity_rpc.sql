-- Migration: 014_lease_capacity_rpc.sql
-- Purpose: Manage quotas, lease settlement, renewal, expiry, and release.
-- Depends on: Foundational schema and RPCs through 013_allowance_charge_rpc.sql;
--   runtime policy-window helpers are defined in 015_policy_window_rpc.sql.
-- Security: SECURITY DEFINER entry points are tenant-bound with an empty search
--   path; account-first locks and lease states fence every admission mutation.

-- 1. Quota windows and lineage

-- Normalize rolling, assignment-anchored, and calendar quota policy into one
-- stable time window by delegating timezone arithmetic to policy_period_window.
-- This helper is read-only and performs no reservation or usage mutation.
CREATE FUNCTION bursar.quota_policy_window(
    p_anchor_at timestamptz,
    p_policy jsonb,
    p_at timestamptz DEFAULT statement_timestamp()
)
RETURNS TABLE (
    window_start timestamptz,
    window_end timestamptz,
    is_rolling boolean
)
LANGUAGE plpgsql
STABLE
SET search_path TO ''
AS $$
DECLARE
    v_type text := p_policy->>'type';
    v_period jsonb := CASE v_type
        WHEN 'rolling' THEN p_policy->'duration'
        WHEN 'plan_assignment' THEN p_policy->'interval'
        WHEN 'calendar' THEN p_policy
    END;
BEGIN
    IF p_anchor_at IS NULL OR NOT pg_catalog.isfinite(p_anchor_at) OR v_period IS NULL THEN
        RAISE EXCEPTION 'invalid quota window policy' USING ERRCODE = '22023';
    END IF;

    is_rolling := v_type = 'rolling';
    SELECT period.window_start, period.window_end INTO window_start, window_end
    FROM bursar.policy_period_window(
        p_anchor_at,
        v_period->>'unit',
        COALESCE((v_period->>'count')::integer, CASE WHEN v_type = 'calendar' THEN 1 END),
        v_type,
        CASE WHEN is_rolling THEN 'UTC' ELSE COALESCE(p_policy->>'timezone', 'UTC') END,
        p_at
    ) AS period;
    RETURN NEXT;
END
$$;

-- Rolling consumption follows the event window across compatible revisions.
-- Live holds count from the start of the assignment, even when their creation
-- falls outside the current window. Aggregate each source before combining it.
CREATE FUNCTION bursar.rolling_quota_totals(
    p_account_id uuid,
    p_plan_key text,
    p_quota_key text,
    p_operation_key text,
    p_measure_key text,
    p_assignment_starts_at timestamptz,
    p_window_start timestamptz,
    p_window_end timestamptz
)
RETURNS TABLE (consumed numeric, reserved numeric)
LANGUAGE sql STABLE STRICT ROWS 1 SET search_path TO '' AS $$
    SELECT usage.amount, holds.amount
    FROM (
        SELECT COALESCE(sum(event.amount), 0) AS amount
        FROM bursar.quota_usage_events AS event
        JOIN bursar.catalog_plans AS plan
          ON plan.id = event.plan_id AND plan.catalog_revision_id = event.catalog_revision_id
        WHERE event.account_id = p_account_id AND plan.plan_key = p_plan_key
          AND event.quota_key = p_quota_key
          AND event.operation_key = p_operation_key
          AND event.measure_key = p_measure_key
          AND event.event_at > p_window_start AND event.event_at <= p_window_end
          AND event.event_at >= p_assignment_starts_at
    ) AS usage
    CROSS JOIN (
        SELECT COALESCE(sum(reservation.amount), 0) AS amount
        FROM bursar.credit_lease_quota_reservations AS reservation
        JOIN bursar.credit_leases AS lease ON lease.id = reservation.lease_id
        JOIN bursar.catalog_plan_quotas AS quota ON quota.id = reservation.catalog_quota_id
        WHERE lease.account_id = p_account_id AND quota.plan_key = p_plan_key
          AND quota.quota_key = p_quota_key
          AND quota.operation_key = p_operation_key
          AND quota.measure_key = p_measure_key
          AND reservation.released_at IS NULL
          AND reservation.created_at >= p_assignment_starts_at
          AND lease.status = 'active' AND lease.expires_at > p_window_end
    ) AS holds
$$;

-- 2. Quota admission, reservation, and accounting

-- Validate exact measure values against every operation quota, combine consumed
-- and lease-reserved lineage, and return a stable domain error when enforcement
-- blocks admission. Callers hold the account lock; blocked events use idempotency
-- keys so retries do not duplicate the admission outcome.
CREATE FUNCTION bursar.check_operation_quotas(
    p_account_id uuid,
    p_plan_id uuid,
    p_catalog_revision_id uuid,
    p_plan_key text,
    p_assignment_starts_at timestamptz,
    p_operation text,
    p_measures jsonb,
    p_idempotency_key text,
    p_event_at timestamptz,
    p_enforce boolean DEFAULT TRUE
)
RETURNS text
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_quota bursar.catalog_plan_quotas;
    v_window record;
    v_amount numeric;
    v_consumed numeric;
    v_reserved numeric;
    v_window_id uuid;
BEGIN
    IF p_plan_id IS NULL THEN
        RETURN NULL;
    END IF;

    FOR v_quota IN
        SELECT *
        FROM bursar.catalog_plan_quotas
        WHERE catalog_revision_id = p_catalog_revision_id
          AND plan_key = p_plan_key
          AND operation_key = p_operation
        ORDER BY quota_key
    LOOP
        IF NOT COALESCE(p_measures, '{}'::jsonb) ? v_quota.measure_key THEN
            RETURN 'missing_quota_measure';
        END IF;

        -- The public RPC already validated the entire measure object. Only
        -- quota quantities need to fit the six-decimal accounting domain.
        v_amount := round((p_measures->>v_quota.measure_key)::numeric, 6);
        IF NOT bursar.is_credit_numeric(v_amount) THEN
            RETURN 'invalid_measure';
        END IF;

        -- Settlement validates actual measures without re-admitting the lease.
        CONTINUE WHEN NOT p_enforce OR v_quota.enforcement <> 'block';

        SELECT *
        INTO v_window
        FROM bursar.quota_policy_window(
            p_assignment_starts_at,
            v_quota.window_policy,
            p_event_at
        );

        IF v_window.is_rolling THEN
            SELECT totals.consumed, totals.reserved INTO v_consumed, v_reserved
            FROM bursar.rolling_quota_totals(
                p_account_id, v_quota.plan_key, v_quota.quota_key, v_quota.operation_key, v_quota.measure_key,
                p_assignment_starts_at, v_window.window_start, v_window.window_end
            ) AS totals;
        ELSE
            SELECT consumed, reserved
            INTO v_consumed, v_reserved
            FROM bursar.quota_windows
            WHERE account_id = p_account_id
              AND plan_id = p_plan_id
              AND catalog_revision_id = p_catalog_revision_id
              AND quota_key = v_quota.quota_key
              AND window_start = v_window.window_start
              AND window_end = v_window.window_end;
            IF NOT FOUND THEN
                v_consumed := 0;
                v_reserved := 0;
            END IF;
        END IF;

        IF v_consumed + v_reserved + v_amount > v_quota.quota_limit THEN
            INSERT INTO bursar.quota_windows (
                account_id, plan_id, catalog_revision_id, quota_key, operation_key, measure_key,
                window_start, window_end, quota_limit, enforcement, reserved, consumed
            )
            VALUES (
                p_account_id, p_plan_id, p_catalog_revision_id,
                v_quota.quota_key, v_quota.operation_key, v_quota.measure_key,
                v_window.window_start, v_window.window_end, v_quota.quota_limit,
                v_quota.enforcement, v_reserved, v_consumed
            )
            ON CONFLICT ON CONSTRAINT quota_window_identity DO UPDATE
            SET reserved = EXCLUDED.reserved, consumed = EXCLUDED.consumed
            RETURNING id INTO v_window_id;

            INSERT INTO bursar.quota_events(account_id, quota_window_id, event_type, idempotency_key)
            VALUES (p_account_id, v_window_id, 'blocked', p_idempotency_key)
            ON CONFLICT ON CONSTRAINT quota_event_identity DO NOTHING;
            RETURN 'quota_exceeded';
        END IF;
    END LOOP;
    RETURN NULL;
END
$$;

-- Materialize the admitted lease's quota holds in deterministic quota-key order.
-- Non-rolling windows update their cached reserved amount; rolling policies retain
-- reservation lineage only. The caller's account lock fences concurrent admission.
CREATE FUNCTION bursar.reserve_operation_quotas(
    p_lease bursar.credit_leases,
    p_plan_key text,
    p_assignment_starts_at timestamptz
)
RETURNS void
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_quota bursar.catalog_plan_quotas;
    v_window record;
    v_amount numeric;
    v_window_id uuid;
BEGIN
    FOR v_quota IN
        SELECT *
        FROM bursar.catalog_plan_quotas
        WHERE catalog_revision_id = p_lease.catalog_revision_id
          AND plan_key = p_plan_key
          AND operation_key = p_lease.operation
        ORDER BY quota_key
    LOOP
        v_amount := round((p_lease.measures->>v_quota.measure_key)::numeric, 6);
        CONTINUE WHEN v_amount = 0;

        SELECT *
        INTO v_window
        FROM bursar.quota_policy_window(
            p_assignment_starts_at,
            v_quota.window_policy,
            p_lease.created_at
        );
        v_window_id := NULL;

        IF NOT v_window.is_rolling THEN
            INSERT INTO bursar.quota_windows AS existing (
                account_id, plan_id, catalog_revision_id, quota_key, operation_key, measure_key,
                window_start, window_end, quota_limit, enforcement, reserved
            )
            VALUES (
                p_lease.account_id, p_lease.plan_id, p_lease.catalog_revision_id,
                v_quota.quota_key, v_quota.operation_key, v_quota.measure_key,
                v_window.window_start, v_window.window_end, v_quota.quota_limit,
                v_quota.enforcement, v_amount
            )
            ON CONFLICT ON CONSTRAINT quota_window_identity DO UPDATE
            SET reserved = existing.reserved + EXCLUDED.reserved
            RETURNING id INTO v_window_id;
        END IF;

        INSERT INTO bursar.credit_lease_quota_reservations(
            lease_id, catalog_quota_id, quota_window_id, amount, created_at
        )
        VALUES (p_lease.id, v_quota.id, v_window_id, v_amount, p_lease.created_at);
    END LOOP;
END
$$;

-- Release each outstanding lease quota hold once, locking reservations in stable
-- window/quota order and marking them released. Cached window underflow is treated
-- as an invariant failure so a partial release cannot become a stable outcome.
CREATE FUNCTION bursar.release_lease_quota_reservations(
    p_lease_id uuid
)
RETURNS void
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_reservation record;
BEGIN
    FOR v_reservation IN
        SELECT *
        FROM bursar.credit_lease_quota_reservations
        WHERE lease_id = p_lease_id
          AND released_at IS NULL
        ORDER BY quota_window_id NULLS LAST, catalog_quota_id
        FOR UPDATE
    LOOP
        IF v_reservation.quota_window_id IS NOT NULL THEN
            UPDATE bursar.quota_windows
            SET reserved = reserved - v_reservation.amount
            WHERE id = v_reservation.quota_window_id
              AND reserved >= v_reservation.amount;

            IF NOT FOUND THEN
                RAISE EXCEPTION
                    'lease quota release is inconsistent'
                    USING ERRCODE = '23514';
            END IF;
        END IF;

        UPDATE bursar.credit_lease_quota_reservations
        SET released_at = clock_timestamp()
        WHERE lease_id = v_reservation.lease_id
          AND catalog_quota_id = v_reservation.catalog_quota_id;
    END LOOP;
END
$$;

-- Append exact quota usage events after a successful non-replayed charge, update
-- cached non-rolling consumption under row locks, and emit threshold events
-- idempotently. Rolling windows remain event-derived; uniqueness rejects any
-- accidental duplicate invocation instead of double-counting quota usage.
CREATE FUNCTION bursar.record_operation_quotas(
    p_account_id uuid,
    p_plan_id uuid,
    p_catalog_revision_id uuid,
    p_plan_key text,
    p_assignment_starts_at timestamptz,
    p_operation text,
    p_measures jsonb,
    p_usage_charge_id uuid,
    p_idempotency_key text,
    p_event_at timestamptz,
    p_metadata jsonb DEFAULT '{}'::jsonb
)
RETURNS void
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_quota bursar.catalog_plan_quotas;
    v_window record;
    v_amount numeric;
    v_before numeric;
    v_after numeric;
    v_reserved numeric;
    v_window_id uuid;
    v_threshold integer;
    v_digest bytea;
BEGIN
    IF p_plan_id IS NULL THEN
        RETURN;
    END IF;

    -- check_operation_quotas validated the same inputs before posting.
    FOR v_quota IN
        SELECT *
        FROM bursar.catalog_plan_quotas
        WHERE catalog_revision_id = p_catalog_revision_id
          AND plan_key = p_plan_key
          AND operation_key = p_operation
        ORDER BY quota_key
    LOOP
        v_amount := round((p_measures->>v_quota.measure_key)::numeric, 6);
        CONTINUE WHEN v_amount = 0;

        SELECT *
        INTO v_window
        FROM bursar.quota_policy_window(
            p_assignment_starts_at,
            v_quota.window_policy,
            p_event_at
        );

        IF v_window.is_rolling THEN
            SELECT totals.consumed, totals.reserved INTO v_before, v_reserved
            FROM bursar.rolling_quota_totals(
                p_account_id, v_quota.plan_key, v_quota.quota_key, v_quota.operation_key, v_quota.measure_key,
                p_assignment_starts_at, v_window.window_start, v_window.window_end
            ) AS totals;
            v_window_id := NULL;
        ELSE
            INSERT INTO bursar.quota_windows AS existing (
                account_id, plan_id, catalog_revision_id, quota_key, operation_key, measure_key,
                window_start, window_end, quota_limit, enforcement, consumed
            )
            VALUES (
                p_account_id, p_plan_id, p_catalog_revision_id,
                v_quota.quota_key, v_quota.operation_key, v_quota.measure_key,
                v_window.window_start, v_window.window_end, v_quota.quota_limit,
                v_quota.enforcement, v_amount
            )
            ON CONFLICT ON CONSTRAINT quota_window_identity DO UPDATE
            SET consumed = existing.consumed + EXCLUDED.consumed
            RETURNING id, consumed - v_amount INTO v_window_id, v_before;
        END IF;

        v_digest := pg_catalog.sha256(
            convert_to(
                jsonb_build_object(
                    'catalog_quota_id', v_quota.id,
                    'amount', bursar.digest_numeric_text(v_amount),
                    'usage_charge_id', p_usage_charge_id,
                    'event_at', extract(epoch FROM p_event_at),
                    'metadata', COALESCE(p_metadata, '{}'::jsonb)
                )::text,
                'UTF8'
            )
        );

        INSERT INTO bursar.quota_usage_events(
            account_id,
            plan_id,
            catalog_revision_id,
            catalog_quota_id,
            quota_window_id,
            quota_key,
            operation_key,
            measure_key,
            amount,
            event_at,
            usage_charge_id,
            idempotency_key,
            request_digest,
            metadata
        )
        VALUES(
            p_account_id,
            p_plan_id,
            p_catalog_revision_id,
            v_quota.id,
            v_window_id,
            v_quota.quota_key,
            v_quota.operation_key,
            v_quota.measure_key,
            v_amount,
            p_event_at,
            p_usage_charge_id,
            p_idempotency_key,
            v_digest,
            COALESCE(p_metadata, '{}'::jsonb)
        );

        v_after := v_before + v_amount;

        FOREACH v_threshold IN ARRAY v_quota.emit_at_percent LOOP
            IF v_before * 100 < v_quota.quota_limit * v_threshold
               AND v_after * 100 >= v_quota.quota_limit * v_threshold
            THEN
                IF v_window_id IS NULL THEN
                    INSERT INTO bursar.quota_windows (
                        account_id, plan_id, catalog_revision_id, quota_key, operation_key, measure_key,
                        window_start, window_end, quota_limit, enforcement, reserved, consumed
                    )
                    VALUES (
                        p_account_id, p_plan_id, p_catalog_revision_id,
                        v_quota.quota_key, v_quota.operation_key, v_quota.measure_key,
                        v_window.window_start, v_window.window_end, v_quota.quota_limit,
                        v_quota.enforcement, v_reserved, v_after
                    )
                    ON CONFLICT ON CONSTRAINT quota_window_identity DO UPDATE
                    SET reserved = EXCLUDED.reserved, consumed = EXCLUDED.consumed
                    RETURNING id INTO v_window_id;
                END IF;

                INSERT INTO bursar.quota_events(
                    account_id, quota_window_id, usage_charge_id, event_type, threshold_percent, idempotency_key
                ) VALUES (
                    p_account_id, v_window_id, p_usage_charge_id, 'threshold', v_threshold, p_idempotency_key
                ) ON CONFLICT ON CONSTRAINT quota_event_identity DO NOTHING;
            END IF;
        END LOOP;
    END LOOP;
END
$$;

-- 3. Lease settlement

-- Release the holds for one unused lease. Claim the state change first so
-- a concurrent expiry sweep cannot release the same allowance twice.
CREATE FUNCTION bursar.finish_unused_lease(
    p_lease_id uuid,
    p_status bursar.lease_status
)
RETURNS void
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_window uuid;
    v_reserved numeric;
BEGIN
    UPDATE bursar.credit_leases
    SET status = p_status
    WHERE id = p_lease_id AND status = 'active'
      AND p_status IN ('expired', 'released')
    RETURNING allowance_window_id, reserved_allowance INTO v_window, v_reserved;

    IF NOT FOUND THEN
        RETURN;
    END IF;

    IF v_window IS NOT NULL THEN
        UPDATE bursar.allowance_windows
        SET reserved = reserved - v_reserved
        WHERE id = v_window AND reserved >= v_reserved;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'lease allowance release is inconsistent'
                USING ERRCODE = '23514';
        END IF;
    END IF;

    PERFORM bursar.release_lease_quota_reservations(p_lease_id);
END
$$;

-- The caller holds the account lock. Lock every expired lease before
-- touching shared windows, matching the worker's lease-before-window order.
CREATE FUNCTION bursar.expire_account_leases(p_account_id uuid, p_at timestamptz)
RETURNS void
LANGUAGE plpgsql SET search_path TO '' AS $$
DECLARE
    v_expired_ids uuid[];
    v_id uuid;
BEGIN
    SELECT ARRAY(
        SELECT id FROM bursar.credit_leases
        WHERE account_id = p_account_id AND status = 'active' AND expires_at <= p_at
        ORDER BY expires_at, id
        FOR UPDATE
    ) INTO v_expired_ids;

    FOREACH v_id IN ARRAY v_expired_ids LOOP
        PERFORM bursar.finish_unused_lease(v_id, 'expired');
    END LOOP;
END
$$;

-- Return one subject's account balance, lot state, and active reservation totals.
CREATE FUNCTION bursar.get_credit_state(
    p_subject_id uuid
)
RETURNS TABLE (
    balance numeric,
    reserved numeric,
    available numeric,
    lifetime_purchased numeric
)
LANGUAGE sql
STABLE
SET search_path TO ''
AS $$
    WITH account AS (
        SELECT id, balance, lifetime_purchased
        FROM bursar.credit_accounts
        WHERE subject_id = p_subject_id
          AND account_kind = 'personal'
    ),
    expired AS (
        SELECT COALESCE(sum(lot.granted - lot.consumed), 0) AS amount
        FROM account
        JOIN bursar.credit_lots AS lot ON lot.account_id = account.id
        WHERE lot.consumed < lot.granted
          AND lot.expires_at <= statement_timestamp()
    ),
    holds AS (
        SELECT COALESCE(
            sum(lease.reserved_amount - lease.reserved_allowance),
            0
        ) AS amount
        FROM account
        JOIN bursar.credit_leases AS lease ON lease.account_id = account.id
        WHERE lease.status = 'active'
          AND lease.expires_at > statement_timestamp()
    )
    SELECT
        account.balance - expired.amount,
        holds.amount,
        account.balance - expired.amount - holds.amount,
        account.lifetime_purchased::numeric
    FROM account
    CROSS JOIN expired
    CROSS JOIN holds
$$;

-- Both posting paths already know the exact charge, including on replay.
-- Allowance-only charges have no ledger entry or lot allocations.
CREATE FUNCTION bursar.usage_receipt_details(p_account_id uuid, p_charge_id uuid)
RETURNS TABLE (
    ledger_entry_id uuid, requested numeric, allowance_covered numeric, balance_after numeric, bucket_breakdown jsonb
)
LANGUAGE sql STABLE SET search_path TO '' AS $$
    SELECT
        charge.ledger_entry_id,
        charge.requested::numeric,
        charge.allowance_covered::numeric,
        COALESCE(entry.balance_after, charge.zero_charge_balance)::numeric,
        COALESCE((
            SELECT jsonb_object_agg(bucket.bucket_key, bucket.amount::text)
            FROM (
                SELECT lot.bucket_key, sum(allocation.amount) AS amount
                FROM bursar.credit_lot_allocations AS allocation
                JOIN bursar.credit_lots AS lot ON lot.id = allocation.lot_id
                WHERE allocation.debit_entry_id = charge.ledger_entry_id
                  AND lot.account_id = charge.account_id
                GROUP BY lot.bucket_key
            ) AS bucket
        ), '{}'::jsonb)
    FROM bursar.credit_usage_charges AS charge
    LEFT JOIN bursar.credit_ledger_entries AS entry ON entry.id = charge.ledger_entry_id
    WHERE charge.id = p_charge_id AND charge.account_id = p_account_id
$$;

-- Lock the tenant account and lease, verify the canonical settlement digest, and
-- transition through settling so the lease's own hold is excluded exactly once.
-- Charging, allowance/quota release, usage recording, and the terminal settled
-- result commit atomically; replays return stored IDs and divergent retries conflict.
CREATE FUNCTION bursar.settle_lease(
    p_subject_id uuid,
    p_lease_id uuid,
    p_actual numeric,
    p_idempotency_key text,
    p_feature text DEFAULT NULL,
    p_model text DEFAULT NULL,
    p_region text DEFAULT NULL,
    p_measures jsonb DEFAULT '{}'::jsonb,
    p_dimensions jsonb DEFAULT '{}'::jsonb,
    p_metadata jsonb DEFAULT '{}'::jsonb
)
RETURNS TABLE (
    ledger_entry_id uuid,
    charge_id uuid,
    settled_amount numeric,
    replayed boolean,
    error_code text,
    allowance_covered numeric,
    balance_after numeric,
    bucket_breakdown jsonb
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_account uuid;
    v_lease bursar.credit_leases;
    v_plan bursar.catalog_plans;
    v_assignment_start timestamptz;
    v_allowance_window bursar.allowance_windows;
    v_post record;
    v_allowance numeric := 0;
    v_allowance_start timestamptz;
    v_allowance_end timestamptz;
    v_feature text;
    v_metadata jsonb;
    v_settlement_digest bytea;
    v_quota_error text;
    v_event_at timestamptz;
    v_negative_actual boolean := p_actual < 0;
BEGIN
    settled_amount := 0;
    replayed := false;
    p_actual := round(p_actual, 6);

    IF p_subject_id IS NULL
       OR p_lease_id IS NULL
       OR p_actual IS NULL
       OR NOT bursar.is_credit_numeric(p_actual)
       OR v_negative_actual
       OR NOT bursar.is_nonempty_bounded_text(p_idempotency_key, 255)
       OR (
           p_feature IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_feature, 255)
       )
       OR (
           p_model IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_model, 255)
       )
       OR (
           p_region IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_region, 255)
       )
       OR NOT bursar.valid_measure_object(
           COALESCE(p_measures, '{}'::jsonb),
           16384
       )
       OR NOT bursar.valid_dimension_object(
           COALESCE(p_dimensions, '{}'::jsonb),
           65536
       )
       OR NOT bursar.is_bounded_json_object(
           COALESCE(p_metadata, '{}'::jsonb),
           524288
       )
    THEN
        error_code := 'invalid_request';
        RETURN NEXT;
        RETURN;
    END IF;

    v_account := bursar.account_for_subject(p_subject_id, p_create => false);

    SELECT *
    INTO v_lease
    FROM bursar.credit_leases
    WHERE id = p_lease_id
      AND account_id = v_account
    FOR UPDATE;

    IF NOT FOUND THEN
        error_code := 'missing_lease';
        RETURN NEXT;
        RETURN;
    END IF;

    v_feature := COALESCE(p_feature, v_lease.feature);
    v_metadata := COALESCE(v_lease.metadata, '{}'::jsonb)
        || COALESCE(p_metadata, '{}'::jsonb)
        || jsonb_build_object('lease_id', p_lease_id);

    IF NOT bursar.is_bounded_json_object(v_metadata, 1048576) THEN
        error_code := 'invalid_request';
        RETURN NEXT;
        RETURN;
    END IF;

    -- Lease metadata is compacted after terminal retention. Digest the
    -- settlement caller's metadata, not the merged reporting payload, so an
    -- exact retry stays comparable after compaction while changes still conflict.
    v_settlement_digest := pg_catalog.sha256(
        convert_to(
            jsonb_build_object(
                'lease_id', p_lease_id,
                'actual', bursar.digest_numeric_text(p_actual),
                'idempotency_key', p_idempotency_key,
                'feature', v_feature,
                'model', p_model,
                'region', p_region,
                'measures', COALESCE(p_measures, '{}'::jsonb),
                'dimensions', COALESCE(p_dimensions, '{}'::jsonb),
                'metadata', COALESCE(p_metadata, '{}'::jsonb)
            )::text,
            'UTF8'
        )
    );

    IF v_lease.status = 'settled' THEN
        IF v_lease.settlement_request_digest
           IS DISTINCT FROM v_settlement_digest
        THEN
            error_code := 'settlement_conflict';
            RETURN NEXT;
            RETURN;
        END IF;

        RETURN QUERY
        SELECT details.ledger_entry_id, v_lease.usage_charge_id, details.requested, true, NULL::text,
               details.allowance_covered, details.balance_after, details.bucket_breakdown
        FROM bursar.usage_receipt_details(v_account, v_lease.usage_charge_id) AS details;
        RETURN;
    END IF;

    IF v_lease.status = 'released' THEN
        error_code := 'released_lease';
        RETURN NEXT;
        RETURN;
    END IF;

    IF v_lease.status = 'settling' THEN
        error_code := 'lease_in_progress';
        RETURN NEXT;
        RETURN;
    END IF;

    -- A transaction may predate the lease deadline or have waited on a lock.
    -- Use the same instant to test this lease and release sibling holds.
    v_event_at := clock_timestamp();
    IF v_lease.status = 'expired' OR v_lease.expires_at <= v_event_at THEN
        IF v_lease.status = 'active' THEN
            PERFORM bursar.finish_unused_lease(v_lease.id, 'expired');
        END IF;

        error_code := 'expired_lease';
        RETURN NEXT;
        RETURN;
    END IF;

    PERFORM bursar.expire_account_leases(v_account, v_event_at);
    IF v_lease.plan_id IS NOT NULL THEN
        SELECT *
        INTO v_plan
        FROM bursar.catalog_plans
        WHERE id = v_lease.plan_id
          AND catalog_revision_id = v_lease.catalog_revision_id;

        -- Settlement follows the assignment under which this lease was admitted,
        -- even after a rollout or a subsequent assignment to the same plan.
        SELECT assignment.starts_at INTO v_assignment_start
        FROM (
            SELECT starts_at, ends_at FROM bursar.account_plan_assignments
            WHERE account_id = v_account AND plan_id = v_lease.plan_id
              AND catalog_revision_id = v_lease.catalog_revision_id
            UNION ALL
            SELECT starts_at, ends_at FROM bursar.account_plan_assignment_history
            WHERE account_id = v_account AND plan_id = v_lease.plan_id
              AND catalog_revision_id = v_lease.catalog_revision_id
        ) AS assignment
        WHERE assignment.starts_at <= v_lease.created_at
          AND (assignment.ends_at IS NULL OR assignment.ends_at > v_lease.created_at)
        ORDER BY assignment.starts_at DESC
        LIMIT 1;
        IF NOT FOUND THEN
            error_code := 'missing_plan_assignment';
            RETURN NEXT;
            RETURN;
        END IF;

        IF v_plan.credit_allowance_amount IS NOT NULL THEN
            IF v_plan.credit_allowance_reset_anchor = 'rolling' THEN
                SELECT window_start, window_end
                INTO v_allowance_start, v_allowance_end
                FROM bursar.policy_period_window(
                    v_lease.created_at,
                    v_plan.credit_allowance_reset_unit,
                    v_plan.credit_allowance_reset_count,
                    v_plan.credit_allowance_reset_anchor,
                    v_plan.credit_allowance_reset_timezone,
                    v_event_at
                );

                v_allowance := least(
                    p_actual,
                    bursar.rolling_allowance_remaining(
                        v_account, v_lease.plan_id, v_lease.catalog_revision_id,
                        v_plan.credit_allowance_amount, v_allowance_start, v_allowance_end, v_lease.id
                    )
                );
            ELSIF v_lease.allowance_window_id IS NOT NULL THEN
                SELECT *
                INTO v_allowance_window
                FROM bursar.allowance_windows
                WHERE id = v_lease.allowance_window_id
                  AND account_id = v_account
                FOR UPDATE;

                IF NOT FOUND
                   OR v_allowance_window.reserved
                        < v_lease.reserved_allowance
                THEN
                    RAISE EXCEPTION
                        'lease allowance reservation is inconsistent'
                        USING ERRCODE = '23514';
                END IF;

                v_allowance := least(
                    p_actual,
                    greatest(
                        v_allowance_window.allowance
                            - v_allowance_window.consumed
                            - (
                                v_allowance_window.reserved
                                - v_lease.reserved_allowance
                            ),
                        0
                    )
                );
            END IF;
        END IF;
    END IF;

    IF v_lease.plan_id IS NOT NULL AND v_allowance > 0 THEN
        v_allowance := least(
            v_allowance,
            greatest(
                p_actual - bursar.available_credit_before_priority(
                    v_account,
                    v_plan.credit_allowance_priority,
                    v_lease.id
                ),
                0
            )
        );
    END IF;

    v_quota_error := bursar.check_operation_quotas(
        v_account,
        v_lease.plan_id,
        v_lease.catalog_revision_id,
        v_plan.plan_key,
        v_assignment_start,
        v_lease.operation,
        COALESCE(p_measures, '{}'::jsonb),
        p_idempotency_key,
        v_event_at,
        false
    );
    IF v_quota_error IS NOT NULL THEN
        error_code := v_quota_error;
        RETURN NEXT;
        RETURN;
    END IF;

    -- Temporarily release this lease's credit hold. post_credit still accounts
    -- for every other active lease while the account row remains locked.
    UPDATE bursar.credit_leases
    SET status = 'settling'
    WHERE id = v_lease.id;

    SELECT *
    INTO v_post
    FROM bursar.charge_usage(
        p_subject_id,
        v_lease.operation,
        p_actual,
        p_idempotency_key,
        v_feature,
        p_model,
        p_region,
        v_allowance,
        v_metadata,
        v_allowance,
        v_lease.catalog_revision_id,
        v_lease.plan_id,
        NULL,
        v_lease.minimum_balance,
        v_event_at,
        COALESCE(p_measures, '{}'::jsonb),
        COALESCE(p_dimensions, '{}'::jsonb),
        p_allowance_window_id => v_lease.allowance_window_id
    );

    IF v_post.error_code IS NOT NULL THEN
        UPDATE bursar.credit_leases
        SET status = 'active'
        WHERE id = v_lease.id;

        error_code := v_post.error_code;
        RETURN NEXT;
        RETURN;
    END IF;

    PERFORM bursar.release_lease_quota_reservations(v_lease.id);
    PERFORM bursar.record_operation_quotas(
        v_account,
        v_lease.plan_id,
        v_lease.catalog_revision_id,
        v_plan.plan_key,
        v_assignment_start,
        v_lease.operation,
        COALESCE(p_measures, '{}'::jsonb),
        v_post.charge_id,
        p_idempotency_key,
        v_event_at,
        jsonb_build_object(
            'usage_charge_id', v_post.charge_id,
            'source', 'lease_settlement'
        )
    );

    IF v_lease.allowance_window_id IS NOT NULL THEN
        UPDATE bursar.allowance_windows
        SET reserved = reserved - v_lease.reserved_allowance,
            consumed = consumed + v_allowance
        WHERE id = v_lease.allowance_window_id
          AND reserved >= v_lease.reserved_allowance
          AND consumed + v_allowance
                <= allowance - (
                    reserved - v_lease.reserved_allowance
                );

        IF NOT FOUND THEN
            RAISE EXCEPTION
                'lease allowance settlement is inconsistent'
                USING ERRCODE = '23514';
        END IF;
    END IF;

    UPDATE bursar.credit_leases
    SET status = 'settled',
        settlement_request_digest = v_settlement_digest,
        usage_charge_id = v_post.charge_id
    WHERE id = v_lease.id;

    RETURN QUERY
    SELECT details.ledger_entry_id, v_post.charge_id, details.requested, false, NULL::text,
           details.allowance_covered, details.balance_after, details.bucket_breakdown
    FROM bursar.usage_receipt_details(v_account, v_post.charge_id) AS details;
END
$$;

-- 4. Lease renewal, release, and expiry

-- Creation and renewal both reject overflow and calendar intervals that
-- compare positive but do not move the actual deadline forward.
CREATE FUNCTION bursar.lease_deadline(p_at timestamptz, p_ttl interval)
RETURNS timestamptz
LANGUAGE plpgsql STABLE STRICT SET search_path TO '' AS $$
DECLARE
    v_deadline timestamptz;
BEGIN
    v_deadline := p_at + p_ttl;
    RETURN CASE WHEN isfinite(v_deadline) AND v_deadline > p_at THEN v_deadline END;
EXCEPTION
    WHEN datetime_field_overflow THEN
        RETURN NULL;
END
$$;

-- Both actions lock the subject, account and lease in that order. Release
-- returns the terminal status without computing a fresh balance.
CREATE FUNCTION bursar.change_lease(
    p_subject_id uuid,
    p_lease_id uuid,
    p_action text,
    p_ttl interval DEFAULT NULL
)
RETURNS TABLE (
    lease_id uuid,
    status bursar.lease_status,
    reserved_amount numeric,
    error_code text,
    expires_at timestamptz,
    minimum_balance numeric,
    available numeric,
    reserved_total numeric
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_account uuid;
    v_lease record;
    v_now timestamptz;
    v_new_expires_at timestamptz;
BEGIN
    status := 'active';
    reserved_amount := 0;
    IF p_subject_id IS NULL
       OR p_lease_id IS NULL
       OR p_action IS NULL OR p_action NOT IN ('renew', 'release')
       OR (p_action = 'release' AND p_ttl IS NOT NULL)
       OR (p_action = 'renew' AND (
           p_ttl IS NULL OR NOT pg_catalog.isfinite(p_ttl) OR p_ttl <= interval '0'
       ))
    THEN
        error_code := 'invalid_request';
        RETURN NEXT;
        RETURN;
    END IF;

    v_account := bursar.account_for_subject(p_subject_id, p_create => false);

    SELECT lease.status, lease.reserved_amount, lease.expires_at
    INTO v_lease
    FROM bursar.credit_leases AS lease
    WHERE lease.id = p_lease_id AND lease.account_id = v_account
    FOR UPDATE;

    IF NOT FOUND THEN
        error_code := 'missing_lease';
        RETURN NEXT;
        RETURN;
    END IF;

    lease_id := p_lease_id;
    status := v_lease.status;
    reserved_amount := v_lease.reserved_amount;

    IF p_action = 'release' THEN
        IF status = 'active' THEN
            PERFORM bursar.finish_unused_lease(p_lease_id, 'released');
            status := 'released';
        END IF;
        RETURN NEXT;
        RETURN;
    END IF;

    v_now := clock_timestamp();
    v_new_expires_at := bursar.lease_deadline(v_now, p_ttl);
    IF v_new_expires_at IS NULL THEN
        error_code := 'invalid_request';
        RETURN NEXT;
        RETURN;
    END IF;
    IF status = 'active' AND v_lease.expires_at <= v_now THEN
        PERFORM bursar.finish_unused_lease(p_lease_id, 'expired');
        status := 'expired';
    END IF;

    IF status <> 'active' THEN
        error_code := CASE status
            WHEN 'expired' THEN 'expired_lease'
            WHEN 'released' THEN 'released_lease'
            WHEN 'settled' THEN 'settled_lease'
            ELSE 'lease_in_progress'
        END;
    ELSE
        UPDATE bursar.credit_leases AS lease
        SET expires_at = greatest(lease.expires_at, v_new_expires_at)
        WHERE lease.id = p_lease_id
        RETURNING lease.expires_at, lease.minimum_balance INTO expires_at, minimum_balance;

        SELECT state.available, state.reserved INTO STRICT available, reserved_total
        FROM bursar.get_credit_state(p_subject_id) AS state;
    END IF;
    RETURN NEXT;
END
$$;

-- Serialize sweepers per tenant, claim expired leases with SKIP LOCKED, and
-- aggregate allowance releases before releasing quota reservations. The advisory
-- lock and deterministic batch order prevent cross-window deadlocks and double release.
CREATE FUNCTION bursar.expire_leases(
    p_limit integer DEFAULT 100
)
RETURNS TABLE (expired integer)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_count integer;
    v_expected_windows integer;
    v_released_windows integer;
    v_expired_ids uuid[];
    v_expired_id uuid;
    v_now timestamptz;
BEGIN
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 1000 THEN
        RAISE EXCEPTION 'invalid lease expiry limit'
            USING ERRCODE = '22023';
    END IF;

    -- Batches may contain overlapping allowance/quota windows. Serialize
    -- sweepers per tenant so independent SKIP LOCKED batches cannot update
    -- those shared windows in opposite orders and deadlock.
    PERFORM pg_advisory_xact_lock(
        hashtextextended(
            'bursar.tenant:'
            || bursar.require_tenant_id()::text
            || ':leases.expire',
            0
        )
    );

    v_now := clock_timestamp();
    WITH claimed AS (
        SELECT id
        FROM bursar.credit_leases
        WHERE status = 'active'
          AND expires_at <= v_now
        ORDER BY expires_at, id
        FOR UPDATE SKIP LOCKED
        LIMIT p_limit
    ),
    changed AS (
        UPDATE bursar.credit_leases AS lease
        SET status = 'expired'
        FROM claimed
        WHERE lease.id = claimed.id
          AND lease.status = 'active'
        RETURNING
            lease.id,
            lease.allowance_window_id,
            lease.reserved_allowance
    ),
    released_by_window AS (
        SELECT
            allowance_window_id,
            sum(reserved_allowance) AS amount
        FROM changed
        WHERE allowance_window_id IS NOT NULL
        GROUP BY allowance_window_id
    ),
    released AS (
        UPDATE bursar.allowance_windows AS allowance
        SET reserved = allowance.reserved - release.amount
        FROM released_by_window AS release
        WHERE allowance.id = release.allowance_window_id
          AND allowance.reserved >= release.amount
        RETURNING allowance.id
    )
    SELECT
        (SELECT count(*)::integer FROM changed),
        (SELECT count(*)::integer FROM released_by_window),
        (SELECT count(*)::integer FROM released),
        (SELECT array_agg(id) FROM changed)
    INTO
        v_count,
        v_expected_windows,
        v_released_windows,
        v_expired_ids;

    IF v_expected_windows <> v_released_windows THEN
        RAISE EXCEPTION
            'lease allowance expiry is inconsistent'
            USING ERRCODE = '23514';
    END IF;

    FOREACH v_expired_id IN ARRAY COALESCE(v_expired_ids, ARRAY[]::uuid[])
    LOOP
        PERFORM bursar.release_lease_quota_reservations(v_expired_id);
    END LOOP;

    RETURN QUERY SELECT v_count;
END
$$;

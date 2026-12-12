-- Migration: 005_constraints.sql
-- Purpose: Enforce cross-row accounting, lifecycle, catalog, refund, and
--   projection invariants that table checks cannot express.
-- Depends on: 004_billing_tables.sql.
-- Security: Serializes financial checks and prevents cross-tenant relationships.

-- Contents
--   1. Shared projection and outbox support
--   2. Time, billing lifecycle, and mutation guards
--   3. Ledger and lot provenance invariants
--   4. Quota measurement and plan history
--   5. Catalog immutability and projection validation
--   6. Refund bounds

-- 1. Shared projection and outbox support

-- Project billable PostgreSQL-backed usage into sharded daily aggregates when
-- its payload arrives; skip record-only facts and externally stored payloads.
CREATE FUNCTION bursar.project_usage_charge()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_charge bursar.credit_usage_charges;
BEGIN
    SELECT *
    INTO v_charge
    FROM bursar.credit_usage_charges AS charge
    WHERE charge.tenant_id = NEW.tenant_id
      AND charge.id = NEW.charge_id
      AND charge.event_at = NEW.event_at;

    IF NOT FOUND OR v_charge.billing_disposition = 'record_only' THEN
        RETURN NEW;
    END IF;

    IF COALESCE(NULLIF(current_setting('bursar.usage_backend', true), ''), 'postgres') <> 'postgres' THEN
        RETURN NEW;
    END IF;

    INSERT INTO bursar.usage_rollup_contributions (tenant_id, charge_id, event_at)
    VALUES (NEW.tenant_id, NEW.charge_id, NEW.event_at)
    ON CONFLICT DO NOTHING;
    IF NOT FOUND THEN
        RETURN NEW;
    END IF;

    INSERT INTO bursar.usage_daily_rollups (
        tenant_id, usage_day, account_id, operation, model_key, region_key,
        rollup_shard, charged, allowance_covered, charge_count
    )
    VALUES (
        NEW.tenant_id, (NEW.event_at AT TIME ZONE 'UTC')::date,
        v_charge.account_id, v_charge.operation, COALESCE(NEW.model, ''),
        COALESCE(NEW.region, ''), (get_byte(uuid_send(NEW.charge_id), 15) & 31)::smallint,
        v_charge.charged, v_charge.allowance_covered, 1
    )
    ON CONFLICT (usage_day, account_id, operation, model_key, region_key, rollup_shard)
    DO UPDATE SET charged = bursar.usage_daily_rollups.charged + EXCLUDED.charged,
        allowance_covered = bursar.usage_daily_rollups.allowance_covered + EXCLUDED.allowance_covered,
        charge_count = bursar.usage_daily_rollups.charge_count + 1;

    RETURN NEW;
END
$$;

-- Emit each threshold/blocked quota event transactionally with a stable outbox
-- key, making trigger retries harmless to downstream notification delivery.
CREATE FUNCTION bursar.enqueue_quota_notification()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
BEGIN
    INSERT INTO bursar.event_outbox(
        tenant_id,
        topic,
        aggregate_type,
        aggregate_id,
        idempotency_key,
        payload
    )
    VALUES(
        NEW.tenant_id,
        CASE NEW.event_type
            WHEN 'threshold' THEN 'quota.threshold_reached'
            ELSE 'quota.admission_blocked'
        END,
        'quota_event',
        NEW.id,
        'quota-event:' || NEW.id::text,
        jsonb_strip_nulls(
            jsonb_build_object(
                'tenant_id', NEW.tenant_id,
                'quota_event_id', NEW.id,
                'quota_window_id', NEW.quota_window_id,
                'usage_charge_id', NEW.usage_charge_id,
                'event_type', NEW.event_type,
                'threshold_percent', NEW.threshold_percent,
                'created_at', NEW.created_at
            )
        )
    )
    ON CONFLICT (tenant_id, idempotency_key) DO NOTHING;

    RETURN NEW;
END
$$;

-- Publish immutable quota measurements and corrections with canonical decimal
-- text so external rolling-window projections can replay exact values.
CREATE FUNCTION bursar.enqueue_quota_measurement()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
BEGIN
    INSERT INTO bursar.event_outbox(
        tenant_id,
        topic,
        aggregate_type,
        aggregate_id,
        idempotency_key,
        payload
    )
    VALUES(
        NEW.tenant_id,
        'quota.measurement_recorded',
        'quota_usage_event',
        NEW.id,
        'quota-usage-event:' || NEW.id::text,
        jsonb_strip_nulls(
            jsonb_build_object(
                'tenant_id', NEW.tenant_id,
                'quota_usage_event_id', NEW.id,
                'account_id', NEW.account_id,
                'catalog_quota_id', NEW.catalog_quota_id,
                'quota_key', NEW.quota_key,
                'operation_key', NEW.operation_key,
                'measure_key', NEW.measure_key,
                'amount', bursar.digest_numeric_text(NEW.amount),
                'event_at', NEW.event_at,
                'usage_charge_id', NEW.usage_charge_id,
                'correction_of_event_id', NEW.correction_of_event_id
            )
        )
    )
    ON CONFLICT (tenant_id, idempotency_key) DO NOTHING;

    RETURN NEW;
END
$$;

-- Notify PostgreSQL-payload consumers only when a webhook first reaches a
-- successful/ignored terminal state; tenant idempotency suppresses duplicate updates.
CREATE FUNCTION bursar.enqueue_completed_billing_event()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
BEGIN
    IF bursar.current_billing_payload_backend() = 'postgres' THEN
        INSERT INTO bursar.event_outbox(
            tenant_id,
            topic,
            aggregate_type,
            aggregate_id,
            idempotency_key,
            payload
        )
        VALUES(
            NEW.tenant_id,
            'billing.webhook_completed',
            'billing_event',
            NEW.id,
            'billing-event-completed:' || NEW.id::text,
            jsonb_build_object(
                'tenant_id', NEW.tenant_id,
                'billing_event_id', NEW.id,
                'provider', NEW.provider,
                'provider_environment', NEW.provider_environment,
                'provider_event_id', NEW.provider_event_id,
                'event_type', NEW.event_type,
                'status', NEW.status,
                'completed_at', NEW.completed_at
            )
        )
        ON CONFLICT (tenant_id, idempotency_key) DO NOTHING;
    END IF;

    RETURN NEW;
END
$$;

-- 2. Time, billing lifecycle, and mutation guards

-- Rearm active personal-account recharge only after an upward balance movement
-- crosses rearm_above, preserving hysteresis around the charge threshold.
CREATE FUNCTION bursar.rearm_auto_recharge_profile()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
BEGIN
    UPDATE bursar.billing_auto_recharge_profiles
    SET armed = true
    WHERE tenant_id = NEW.tenant_id
      AND subject_id = NEW.subject_id
      AND enabled AND NOT armed
      AND state = 'active'
      AND NEW.balance >= rearm_above;

    RETURN NEW;
END
$$;

-- Permit any provider outcome from pending/requires-action states, then constrain
-- later changes to the supported refund and reversible-dispute progressions.
CREATE FUNCTION bursar.validate_billing_payment_transition()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
BEGIN
    -- Refund limits and proportional credit clawbacks use the original gross.
    -- Keep it fixed once the provider settles or a refund reserves any of it.
    IF ROW(NEW.amount_minor, NEW.tax_minor) IS DISTINCT FROM ROW(OLD.amount_minor, OLD.tax_minor)
       AND (
           OLD.status IN ('succeeded', 'partially_refunded', 'refunded', 'disputed')
           OR EXISTS (
               SELECT 1 FROM bursar.billing_refunds
               WHERE tenant_id = OLD.tenant_id AND payment_id = OLD.id
                 AND status IN ('pending', 'succeeded')
           )
       )
    THEN
        RAISE EXCEPTION 'payment amounts are fixed after settlement or refund'
            USING ERRCODE = '23514';
    END IF;

    IF NEW.status = OLD.status THEN
        RETURN NEW;
    END IF;

    IF OLD.status IN ('pending', 'requires_action')
       OR (OLD.status = 'failed' AND NEW.status = 'succeeded')
       OR (
           OLD.status = 'succeeded'
           AND NEW.status IN (
               'partially_refunded', 'refunded', 'disputed'
           )
       )
       OR (
           OLD.status = 'partially_refunded'
           AND NEW.status IN ('refunded', 'disputed')
       )
       OR (
           OLD.status = 'disputed'
           AND NEW.status IN (
               'succeeded', 'partially_refunded', 'refunded'
           )
       )
    THEN
        RETURN NEW;
    END IF;

    RAISE EXCEPTION 'invalid billing payment status transition: % -> %',
        OLD.status,
        NEW.status
        USING ERRCODE = '23514';
END
$$;

-- Let a pending refund reach any provider outcome once, then make its terminal
-- state immutable apart from idempotent same-state updates.
CREATE FUNCTION bursar.validate_billing_refund_transition()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
BEGIN
    IF NEW.status = OLD.status OR OLD.status = 'pending' THEN
        RETURN NEW;
    END IF;

    RAISE EXCEPTION 'invalid billing refund status transition: % -> %',
        OLD.status,
        NEW.status
        USING ERRCODE = '23514';
END
$$;

-- Reject protected writes outside Bursar's transaction-scoped internal mutation
-- convention; privileges and RLS remain the authorization boundaries.
CREATE FUNCTION bursar.require_internal_mutation()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
BEGIN
    IF current_setting('bursar.mutation_context', true)
       IS DISTINCT FROM 'internal'
    THEN
        RAISE EXCEPTION 'direct mutation not allowed'
            USING ERRCODE = '42501';
    END IF;

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;

    RETURN NEW;
END
$$;

-- Maintain timestamps consumed by SDKs and retention jobs.
CREATE FUNCTION bursar.touch_updated_at()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
BEGIN
    NEW.updated_at := now();
    RETURN NEW;
END
$$;

-- Expose a stable lifecycle predicate for routines that reject new activity
-- after pseudonymization; relational checks separately handle missing subjects.
CREATE FUNCTION bursar.is_subject_pseudonymized(
    p_subject_id uuid
)
RETURNS boolean
LANGUAGE sql STABLE
SET search_path TO ''
AS $$
    SELECT COALESCE(
        (
            SELECT subject.pseudonymized_at IS NOT NULL
            FROM bursar.subjects AS subject
            WHERE subject.tenant_id = bursar.current_tenant_id()
              AND subject.id = p_subject_id
        ),
        false
    )
$$;

-- 3. Ledger and lot provenance invariants

-- Lock the account before appending a ledger row, require exact balance
-- continuity, and keep corrective references within the same account.
CREATE FUNCTION bursar.check_ledger_balance()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_balance numeric;
    v_reference_account uuid;
BEGIN
    SELECT balance
    INTO v_balance
    FROM bursar.credit_accounts
    WHERE tenant_id = NEW.tenant_id AND id = NEW.account_id
    FOR UPDATE;

    IF NOT FOUND OR NEW.balance_after <> v_balance + NEW.amount THEN
        RAISE EXCEPTION 'ledger balance invariant violated'
            USING ERRCODE = '23514';
    END IF;

    IF NEW.reference_entry_id IS NOT NULL THEN
        SELECT account_id
        INTO v_reference_account
        FROM bursar.credit_ledger_entries
        WHERE tenant_id = NEW.tenant_id AND id = NEW.reference_entry_id;

        IF v_reference_account IS DISTINCT FROM NEW.account_id THEN
            RAISE EXCEPTION 'ledger reference belongs to another account'
                USING ERRCODE = '23514';
        END IF;
    END IF;

    RETURN NEW;
END
$$;

-- Require each lot to originate from a positive ledger entry on the same
-- account and never claim more credits than that entry issued.
CREATE FUNCTION bursar.check_credit_lot()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_entry_account uuid;
    v_entry_amount numeric;
BEGIN
    SELECT account_id, amount
    INTO v_entry_account, v_entry_amount
    FROM bursar.credit_ledger_entries
    WHERE tenant_id = NEW.tenant_id AND id = NEW.source_entry_id
    FOR UPDATE;

    IF NOT FOUND
       OR v_entry_account <> NEW.account_id
       OR v_entry_amount <= 0
       OR NEW.granted > v_entry_amount
    THEN
        RAISE EXCEPTION 'credit lot source invariant violated'
            USING ERRCODE = '23514';
    END IF;

    RETURN NEW;
END
$$;

-- Bind every additional lot source to a positive same-account ledger entry and
-- cap the source amount at the entry's exact value.
CREATE FUNCTION bursar.check_credit_lot_source()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_entry_account uuid;
    v_entry_amount numeric;
    v_lot_account uuid;
    v_lot_granted numeric;
    v_existing_sources numeric;
BEGIN
    SELECT account_id, amount
    INTO v_entry_account, v_entry_amount
    FROM bursar.credit_ledger_entries
    WHERE tenant_id = NEW.tenant_id AND id = NEW.ledger_entry_id
    FOR UPDATE;

    SELECT account_id, granted
    INTO v_lot_account, v_lot_granted
    FROM bursar.credit_lots
    WHERE tenant_id = NEW.tenant_id AND id = NEW.lot_id
    FOR UPDATE;

    SELECT COALESCE(sum(amount), 0)
    INTO v_existing_sources
    FROM bursar.credit_lot_sources
    WHERE tenant_id = NEW.tenant_id AND lot_id = NEW.lot_id;

    IF v_entry_account IS NULL
       OR v_entry_account <> v_lot_account
       OR v_entry_amount <= 0
       OR NEW.amount > v_entry_amount
       OR v_existing_sources + NEW.amount > v_lot_granted
    THEN
        RAISE EXCEPTION 'credit lot source invariant violated'
            USING ERRCODE = '23514';
    END IF;

    RETURN NEW;
END
$$;

-- Serialize against the debit and lot, enforce same-account provenance, and
-- prevent cumulative lot allocations from exceeding the negative entry.
CREATE FUNCTION bursar.check_lot_allocation()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_debit numeric;
    v_account uuid;
    v_lot_account uuid;
    v_total numeric;
BEGIN
    SELECT amount, account_id
    INTO v_debit, v_account
    FROM bursar.credit_ledger_entries
    WHERE tenant_id = NEW.tenant_id AND id = NEW.debit_entry_id
    FOR UPDATE;

    SELECT account_id
    INTO v_lot_account
    FROM bursar.credit_lots
    WHERE tenant_id = NEW.tenant_id AND id = NEW.lot_id
    FOR UPDATE;

    IF v_debit IS NULL OR v_debit >= 0 OR v_account <> v_lot_account THEN
        RAISE EXCEPTION 'invalid lot allocation'
            USING ERRCODE = '23514';
    END IF;

    SELECT COALESCE(sum(amount), 0)
    INTO v_total
    FROM bursar.credit_lot_allocations
    WHERE tenant_id = NEW.tenant_id AND debit_entry_id = NEW.debit_entry_id;

    IF v_total + NEW.amount > -v_debit THEN
        RAISE EXCEPTION 'lot allocations exceed debit'
            USING ERRCODE = '23514';
    END IF;

    RETURN NEW;
END
$$;

-- Keep source splits within one lot and cap both the allocation total and each
-- source's net consumed amount after restorations.
CREATE FUNCTION bursar.check_lot_source_allocation()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_allocation_lot uuid;
    v_allocation_amount numeric;
    v_source_lot uuid;
    v_source_amount numeric;
    v_allocation_total numeric;
    v_source_consumed numeric;
BEGIN
    SELECT lot_id, amount
    INTO v_allocation_lot, v_allocation_amount
    FROM bursar.credit_lot_allocations
    WHERE tenant_id = NEW.tenant_id AND id = NEW.lot_allocation_id
    FOR UPDATE;

    SELECT lot_id, amount
    INTO v_source_lot, v_source_amount
    FROM bursar.credit_lot_sources
    WHERE tenant_id = NEW.tenant_id AND id = NEW.lot_source_id
    FOR UPDATE;

    SELECT COALESCE(sum(amount), 0)
    INTO v_allocation_total
    FROM bursar.credit_lot_source_allocations
    WHERE tenant_id = NEW.tenant_id AND lot_allocation_id = NEW.lot_allocation_id;

    SELECT
        COALESCE((
            SELECT sum(source_allocation.amount)
            FROM bursar.credit_lot_source_allocations AS source_allocation
            WHERE source_allocation.tenant_id = NEW.tenant_id AND source_allocation.lot_source_id = NEW.lot_source_id
        ), 0)
        - COALESCE((
            SELECT sum(restored.amount)
            FROM bursar.credit_lot_source_restorations AS restored
            JOIN bursar.credit_lot_source_allocations AS source_allocation
              ON source_allocation.tenant_id = restored.tenant_id
             AND source_allocation.id = restored.source_allocation_id
            WHERE source_allocation.tenant_id = NEW.tenant_id AND source_allocation.lot_source_id = NEW.lot_source_id
        ), 0)
    INTO v_source_consumed;

    IF v_allocation_lot IS NULL
       OR v_source_lot IS NULL
       OR v_allocation_lot <> v_source_lot
       OR v_allocation_total + NEW.amount > v_allocation_amount
       OR v_source_consumed + NEW.amount > v_source_amount
    THEN
        RAISE EXCEPTION 'invalid lot source allocation'
            USING ERRCODE = '23514';
    END IF;

    RETURN NEW;
END
$$;

-- Require refunds to reference the original same-account debit and cap restored
-- credits by both the selected allocation and the refund ledger amount.
CREATE FUNCTION bursar.check_lot_restoration()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_refund_account uuid;
    v_refund_amount numeric;
    v_reference_entry uuid;
    v_debit_entry uuid;
    v_lot uuid;
    v_allocation_amount numeric;
    v_restored numeric;
    v_refund_restored numeric;
BEGIN
    SELECT account_id, amount, reference_entry_id
    INTO v_refund_account, v_refund_amount, v_reference_entry
    FROM bursar.credit_ledger_entries
    WHERE tenant_id = NEW.tenant_id AND id = NEW.refund_entry_id
      AND kind = 'refund'
    FOR UPDATE;

    SELECT debit_entry_id, lot_id, amount
    INTO v_debit_entry, v_lot, v_allocation_amount
    FROM bursar.credit_lot_allocations
    WHERE tenant_id = NEW.tenant_id AND id = NEW.original_allocation_id
    FOR UPDATE;

    IF v_refund_amount IS NULL
       OR v_refund_amount <= 0
       OR v_reference_entry IS DISTINCT FROM v_debit_entry
       OR v_lot IS DISTINCT FROM NEW.lot_id
       OR NOT EXISTS (
           SELECT 1
           FROM bursar.credit_lots
           WHERE tenant_id = NEW.tenant_id AND id = NEW.lot_id
             AND account_id = v_refund_account
       )
    THEN
        RAISE EXCEPTION 'invalid lot restoration'
            USING ERRCODE = '23514';
    END IF;

    SELECT COALESCE(sum(amount), 0)
    INTO v_restored
    FROM bursar.credit_lot_restorations
    WHERE tenant_id = NEW.tenant_id AND original_allocation_id = NEW.original_allocation_id;

    SELECT COALESCE(sum(amount), 0)
    INTO v_refund_restored
    FROM bursar.credit_lot_restorations
    WHERE tenant_id = NEW.tenant_id AND refund_entry_id = NEW.refund_entry_id;

    IF v_restored + NEW.amount > v_allocation_amount
       OR v_refund_restored + NEW.amount > v_refund_amount
    THEN
        RAISE EXCEPTION 'lot restoration exceeds source'
            USING ERRCODE = '23514';
    END IF;

    RETURN NEW;
END
$$;

-- Mirror lot restoration at source granularity without exceeding either the
-- restoration total or the original source allocation.
CREATE FUNCTION bursar.check_lot_source_restoration()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_original_allocation bigint;
    v_restoration_amount numeric;
    v_source_allocation_id bigint;
    v_source_allocation_amount numeric;
    v_restoration_total numeric;
    v_source_restored numeric;
BEGIN
    SELECT original_allocation_id, amount
    INTO v_original_allocation, v_restoration_amount
    FROM bursar.credit_lot_restorations
    WHERE tenant_id = NEW.tenant_id AND id = NEW.lot_restoration_id
    FOR UPDATE;

    SELECT lot_allocation_id, amount
    INTO v_source_allocation_id, v_source_allocation_amount
    FROM bursar.credit_lot_source_allocations
    WHERE tenant_id = NEW.tenant_id AND id = NEW.source_allocation_id
    FOR UPDATE;

    SELECT COALESCE(sum(amount), 0)
    INTO v_restoration_total
    FROM bursar.credit_lot_source_restorations
    WHERE tenant_id = NEW.tenant_id AND lot_restoration_id = NEW.lot_restoration_id;

    SELECT COALESCE(sum(amount), 0)
    INTO v_source_restored
    FROM bursar.credit_lot_source_restorations
    WHERE tenant_id = NEW.tenant_id AND source_allocation_id = NEW.source_allocation_id;

    IF v_original_allocation IS NULL
       OR v_source_allocation_id IS NULL
       OR v_original_allocation <> v_source_allocation_id
       OR v_restoration_total + NEW.amount > v_restoration_amount
       OR v_source_restored + NEW.amount > v_source_allocation_amount
    THEN
        RAISE EXCEPTION 'invalid lot source restoration'
            USING ERRCODE = '23514';
    END IF;

    RETURN NEW;
END
$$;

-- 4. Quota measurement and plan history

-- Enforce the event-time horizon for original measurements, catalog/charge
-- identity for all rows, and bounded one-level corrections before insertion.
CREATE FUNCTION bursar.check_quota_usage_event()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_quota record;
    v_original bursar.quota_usage_events;
    v_corrected numeric;
    v_max_lateness integer;
BEGIN
    SELECT quota_max_lateness_seconds
    INTO STRICT v_max_lateness
    FROM bursar.storage_settings
    WHERE singleton;

    IF NEW.correction_of_event_id IS NULL
       AND (
           NEW.event_at < now()
               - make_interval(secs => v_max_lateness)
           OR NEW.event_at > now() + interval '5 minutes'
       )
    THEN
        RAISE EXCEPTION 'quota usage event outside accepted time horizon'
            USING ERRCODE = '22023';
    END IF;

    SELECT
        quota.catalog_revision_id,
        quota.plan_key,
        quota.quota_key,
        quota.operation_key,
        quota.measure_key,
        plan.id AS plan_id
    INTO v_quota
    FROM bursar.catalog_plan_quotas AS quota
    JOIN bursar.catalog_plans AS plan
      ON plan.tenant_id = quota.tenant_id
     AND plan.catalog_revision_id = quota.catalog_revision_id
     AND plan.plan_key = quota.plan_key
    WHERE quota.tenant_id = NEW.tenant_id AND quota.id = NEW.catalog_quota_id;

    IF v_quota.catalog_revision_id IS NULL
       OR (
           v_quota.catalog_revision_id,
           v_quota.plan_id,
           v_quota.quota_key,
           v_quota.operation_key,
           v_quota.measure_key
       ) IS DISTINCT FROM (
           NEW.catalog_revision_id,
           NEW.plan_id,
           NEW.quota_key,
           NEW.operation_key,
           NEW.measure_key
       )
       OR NOT EXISTS (
           SELECT 1
           FROM bursar.credit_accounts AS account
           WHERE account.tenant_id = NEW.tenant_id AND account.id = NEW.account_id
       )
       OR (
           NEW.usage_charge_id IS NOT NULL
           AND NOT EXISTS (
               SELECT 1
               FROM bursar.credit_usage_charges AS charge
               WHERE charge.tenant_id = NEW.tenant_id AND charge.id = NEW.usage_charge_id
                 AND charge.account_id = NEW.account_id
           )
       )
    THEN
        RAISE EXCEPTION 'invalid quota usage event'
            USING ERRCODE = '23514';
    END IF;

    IF NEW.correction_of_event_id IS NOT NULL THEN
        SELECT *
        INTO v_original
        FROM bursar.quota_usage_events
        WHERE tenant_id = NEW.tenant_id AND id = NEW.correction_of_event_id
        FOR UPDATE;

        IF NOT FOUND
           OR v_original.correction_of_event_id IS NOT NULL
           OR v_original.account_id <> NEW.account_id
           OR v_original.catalog_quota_id <> NEW.catalog_quota_id
           OR v_original.event_at <> NEW.event_at
        THEN
            RAISE EXCEPTION 'quota correction source mismatch'
                USING ERRCODE = '23514';
        END IF;

        SELECT COALESCE(sum(-amount), 0)
        INTO v_corrected
        FROM bursar.quota_usage_events
        WHERE tenant_id = NEW.tenant_id AND correction_of_event_id = NEW.correction_of_event_id;

        IF v_corrected + (-NEW.amount) > v_original.amount THEN
            RAISE EXCEPTION 'quota correction exceeds original event'
                USING ERRCODE = '23514';
        END IF;
    END IF;

    RETURN NEW;
END
$$;

-- Close and archive the prior assignment only when policy-bearing fields change;
-- assignment identity is renewed for a new plan interval and retries deduplicate.
CREATE FUNCTION bursar.archive_plan_assignment()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_end timestamptz;
BEGIN
    IF TG_OP = 'UPDATE'
       AND ROW(
           NEW.plan_id,
           NEW.catalog_revision_id,
           NEW.plan_key,
           NEW.source_type,
           NEW.source_id,
           NEW.starts_at,
           NEW.ends_at
       ) IS NOT DISTINCT FROM ROW(
           OLD.plan_id,
           OLD.catalog_revision_id,
           OLD.plan_key,
           OLD.source_type,
           OLD.source_id,
           OLD.starts_at,
           OLD.ends_at
       )
    THEN
        RETURN NEW;
    END IF;

    v_end := CASE
        WHEN TG_OP = 'UPDATE'
             AND NEW.starts_at > OLD.starts_at
            THEN LEAST(
                COALESCE(OLD.ends_at, NEW.starts_at),
                NEW.starts_at
            )
        ELSE LEAST(COALESCE(OLD.ends_at, now()), now())
    END;

    IF OLD.starts_at < v_end THEN
        INSERT INTO bursar.account_plan_assignment_history(
            tenant_id,
            assignment_id,
            account_id,
            plan_id,
            catalog_revision_id,
            plan_key,
            catalog_revision_pinned,
            source_type,
            source_id,
            starts_at,
            ends_at,
            replacement_reason
        )
        VALUES (
            OLD.tenant_id,
            OLD.assignment_id,
            OLD.account_id,
            OLD.plan_id,
            OLD.catalog_revision_id,
            OLD.plan_key,
            OLD.catalog_revision_pinned,
            OLD.source_type,
            OLD.source_id,
            OLD.starts_at,
            v_end,
            COALESCE(
                NULLIF(
                    current_setting('bursar.assignment_reason', true),
                    ''
                ),
                CASE WHEN TG_OP = 'DELETE' THEN 'removed' ELSE 'reassigned' END
            )
        )
        ON CONFLICT (assignment_id, ends_at) DO NOTHING;
    END IF;

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;

    IF (NEW.plan_id, NEW.catalog_revision_id, NEW.starts_at)
       IS DISTINCT FROM
       (OLD.plan_id, OLD.catalog_revision_id, OLD.starts_at)
    THEN
        NEW.assignment_id := bursar.uuid_v7();
        NEW.created_at := now();
    END IF;

    RETURN NEW;
END
$$;

-- 5. Catalog immutability and projection validation

-- The foreign key enforces existence. The immutable feature row already passed
-- schema validation, so only its plan-specific override remains to be checked.
CREATE FUNCTION bursar.validate_catalog_plan_feature()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM bursar.catalog_entitlement_features AS feature
        WHERE feature.tenant_id = NEW.tenant_id
          AND feature.catalog_revision_id = NEW.catalog_revision_id
          AND feature.feature_key = NEW.feature_key
          AND extensions.jsonb_matches_schema(
              bursar.entitlement_value_schema(feature.definition), NEW.feature_value
          ) IS NOT TRUE
    ) THEN
        RAISE EXCEPTION 'invalid plan entitlement value' USING ERRCODE = '23514';
    END IF;

    RETURN NEW;
END
$$;

-- Operations and rate cards live only in the immutable revision document.
-- Check each projection batch against its revision, fetching the pricing
-- document once per revision, even for plans with many quotas.
CREATE FUNCTION bursar.validate_catalog_pricing_references()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_revision record;
    v_operations jsonb;
    v_cards jsonb;
    v_longest_window bigint;
    v_invalid_duration boolean;
    v_available_seconds bigint;
BEGIN
    FOR v_revision IN
        SELECT r.tenant_id, r.id, r.source_document->'pricing' AS pricing
        FROM (SELECT DISTINCT tenant_id, catalog_revision_id FROM inserted) AS batch
        JOIN bursar.catalog_revisions AS r
          ON r.tenant_id = batch.tenant_id AND r.id = batch.catalog_revision_id
    LOOP
        v_operations := COALESCE(v_revision.pricing->'operations', '{}'::jsonb);
        CASE TG_TABLE_NAME
            WHEN 'catalog_plans' THEN
                v_cards := COALESCE(v_revision.pricing->'rate_cards', '{}'::jsonb);
                IF EXISTS (
                    SELECT 1 FROM inserted AS plan
                    WHERE plan.tenant_id = v_revision.tenant_id AND plan.catalog_revision_id = v_revision.id
                      AND plan.rate_card IS NOT NULL AND NOT v_cards ? plan.rate_card
                ) THEN
                    RAISE EXCEPTION 'plan references an unknown rate card' USING ERRCODE = '23503';
                END IF;
                IF EXISTS (
                    SELECT 1 FROM inserted AS plan
                    WHERE plan.tenant_id = v_revision.tenant_id AND plan.catalog_revision_id = v_revision.id
                      AND NOT v_operations ?& plan.allowed_operations
                ) THEN
                    RAISE EXCEPTION 'plan references an unknown allowed operation' USING ERRCODE = '23503';
                END IF;
            WHEN 'catalog_plan_quotas' THEN
                IF EXISTS (
                    SELECT 1 FROM inserted AS quota
                    WHERE quota.tenant_id = v_revision.tenant_id AND quota.catalog_revision_id = v_revision.id
                      AND (v_operations->quota.operation_key->'measures' ? quota.measure_key) IS NOT TRUE
                ) THEN
                    RAISE EXCEPTION 'quota references an unknown operation measure' USING ERRCODE = '23503';
                END IF;
            WHEN 'catalog_admission_policies' THEN
                IF EXISTS (
                    SELECT 1 FROM inserted AS policy
                    CROSS JOIN LATERAL jsonb_object_keys(policy.definition->'operations') AS op(key)
                    WHERE policy.tenant_id = v_revision.tenant_id AND policy.catalog_revision_id = v_revision.id
                      AND NOT v_operations ? op.key
                ) THEN
                    RAISE EXCEPTION 'admission policy references an unknown operation' USING ERRCODE = '23503';
                END IF;
        END CASE;
    END LOOP;

    -- Retention is global. The longest rolling window bounds the whole batch.
    IF TG_TABLE_NAME = 'catalog_plan_quotas' THEN
        WITH windows AS MATERIALIZED (
            SELECT bursar.policy_duration_seconds(window_policy) AS seconds
            FROM inserted WHERE window_policy->>'type' = 'rolling'
        )
        SELECT max(seconds), bool_or(seconds IS NULL)
        INTO v_longest_window, v_invalid_duration
        FROM windows;

        IF v_invalid_duration THEN
            RAISE EXCEPTION 'invalid rolling quota duration' USING ERRCODE = '23514';
        END IF;

        IF v_longest_window IS NOT NULL THEN
            IF current_setting('transaction_isolation') NOT IN ('read committed', 'read uncommitted') THEN
                RAISE EXCEPTION 'rolling quota publication requires read committed isolation'
                    USING ERRCODE = '0A000';
            END IF;

            -- Retention changes take the exclusive lock before inspecting quotas.
            PERFORM pg_advisory_xact_lock_shared(hashtextextended('bursar.quota.retention', 0));
            SELECT (quota_event_retention_days - quota_correction_window_days - quota_retention_safety_days)
                   * 86400::bigint - quota_max_lateness_seconds
            INTO STRICT v_available_seconds
            FROM bursar.storage_settings
            WHERE singleton;

            IF v_longest_window > v_available_seconds THEN
                RAISE EXCEPTION 'rolling quota exceeds configured event retention horizon'
                    USING ERRCODE = '23514';
            END IF;
        END IF;
    END IF;

    RETURN NULL;
END
$$;

-- Permit referrer-directed awards only for referral-completed programs, keeping
-- recipient semantics consistent with the event that can supply a referrer.
CREATE FUNCTION bursar.validate_catalog_grant_award()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM bursar.catalog_grant_programs
        WHERE tenant_id = NEW.tenant_id AND id = NEW.grant_program_id
          AND catalog_revision_id = NEW.catalog_revision_id
          AND trigger_type <> 'referral_completed'
    ) THEN
        RAISE EXCEPTION
            'referrer grant awards require referral_completed trigger'
            USING ERRCODE = '23514';
    END IF;

    RETURN NEW;
END
$$;

-- The same quantity bounds and minor-unit cap must work for every eligible
-- top-up, including catalogs published directly through SQL.
CREATE FUNCTION bursar.validate_catalog_auto_recharge_policy()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_count integer;
    v_currencies integer;
    v_quantities_valid boolean;
BEGIN
    SELECT count(*), count(DISTINCT currency),
           bool_and(NEW.quantity_min >= min_quantity AND NEW.quantity_max <= max_quantity)
    INTO v_count, v_currencies, v_quantities_valid
    FROM bursar.catalog_topups
    WHERE tenant_id = NEW.tenant_id
      AND catalog_revision_id = NEW.catalog_revision_id
      AND topup_key = ANY(NEW.eligible_topup_keys);

    IF v_count <> cardinality(NEW.eligible_topup_keys) THEN
        RAISE EXCEPTION 'auto-recharge policy references unknown top-up'
            USING ERRCODE = '23503';
    END IF;

    IF v_currencies <> 1 OR NOT v_quantities_valid THEN
        RAISE EXCEPTION 'incompatible auto-recharge top-up currencies or quantities'
            USING ERRCODE = '23514';
    END IF;

    RETURN NEW;
END
$$;

-- Keep a provider lookup permanently mapped to one business object across
-- revisions and require the revision-local offer/topup target to exist.
CREATE FUNCTION bursar.validate_catalog_provider_ref()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM bursar.catalog_provider_refs AS existing
        WHERE existing.tenant_id = NEW.tenant_id
          AND existing.provider = NEW.provider
          AND existing.provider_environment = NEW.provider_environment
          AND existing.lookup_type = NEW.lookup_type
          AND existing.lookup_value = NEW.lookup_value
          AND (
              existing.object_type,
              existing.object_key
          ) IS DISTINCT FROM (
              NEW.object_type,
              NEW.object_key
          )
    )
    THEN
        RAISE EXCEPTION
            'provider lookup identity cannot be reassigned across catalogs'
            USING ERRCODE = '23505';
    END IF;

    IF (
        NEW.object_type = 'offer'
        AND EXISTS (
            SELECT 1
            FROM bursar.catalog_offers
            WHERE tenant_id = NEW.tenant_id
              AND catalog_revision_id = NEW.catalog_revision_id
              AND offer_key = NEW.object_key
        )
    )
    OR (
        NEW.object_type = 'topup'
        AND EXISTS (
            SELECT 1
            FROM bursar.catalog_topups
            WHERE tenant_id = NEW.tenant_id
              AND catalog_revision_id = NEW.catalog_revision_id
              AND topup_key = NEW.object_key
        )
    )
    THEN
        RETURN NEW;
    END IF;

    RAISE EXCEPTION 'catalog provider reference target missing'
        USING ERRCODE = '23503';
END
$$;

-- Serialize activation per tenant, enforce allowed lifecycle transitions, and
-- retire the previous active revision while preserving publication timestamps.
CREATE FUNCTION bursar.one_active_catalog_revision()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.status <> 'draft' THEN
            RAISE EXCEPTION 'catalog revisions are immutable' USING ERRCODE = '55000';
        END IF;
        RETURN OLD;
    END IF;

    IF OLD.status <> 'draft'
       AND (
           NEW.id <> OLD.id
           OR NEW.revision_no <> OLD.revision_no
           OR NEW.yaml_schema_version <> OLD.yaml_schema_version
           OR NEW.source_document <> OLD.source_document
           OR NEW.digest <> OLD.digest
           OR NEW.label IS DISTINCT FROM OLD.label
       )
    THEN
        RAISE EXCEPTION 'catalog revision content is immutable'
            USING ERRCODE = '55000';
    END IF;

    IF NOT (
        NEW.status = OLD.status
        OR (OLD.status = 'draft' AND NEW.status IN ('published', 'active'))
        OR (OLD.status = 'published' AND NEW.status = 'active')
        OR (OLD.status = 'active' AND NEW.status = 'retired')
        OR (OLD.status = 'retired' AND NEW.status = 'active')
    )
    THEN
        RAISE EXCEPTION 'invalid catalog revision transition: % -> %',
            OLD.status,
            NEW.status
            USING ERRCODE = '55000';
    END IF;

    IF NEW.status = 'active' AND OLD.status <> 'active' THEN
        PERFORM pg_advisory_xact_lock(
            hashtextextended(
                'bursar.tenant:'
                || NEW.tenant_id::text
                || ':catalog.active',
                0
            )
        );

        -- Transaction start can predate the last activation. After locking,
        -- share one instant between both revisions and their history intervals.
        NEW.activated_at := clock_timestamp();
        NEW.published_at := COALESCE(OLD.published_at, NEW.activated_at);
        NEW.retired_at := NULL;

        UPDATE bursar.catalog_revisions
        SET status = 'retired',
            retired_at = NEW.activated_at
        WHERE tenant_id = NEW.tenant_id
          AND status = 'active'
          AND id <> NEW.id;

        INSERT INTO bursar.catalog_activation_history(
            tenant_id, catalog_revision_id, activated_at, label
        )
        VALUES (NEW.tenant_id, NEW.id, NEW.activated_at, NEW.label);
    ELSIF NEW.status = 'retired' AND OLD.status = 'active' THEN
        NEW.retired_at := COALESCE(NEW.retired_at, clock_timestamp());

        UPDATE bursar.catalog_activation_history
        SET deactivated_at = NEW.retired_at
        WHERE tenant_id = OLD.tenant_id
          AND catalog_revision_id = OLD.id
          AND deactivated_at IS NULL;
    ELSIF NEW.status = 'published' AND OLD.status = 'draft' THEN
        NEW.published_at := clock_timestamp();
    END IF;

    RETURN NEW;
END
$$;

-- 6. Refund bounds

-- Serialize payment/refund grants, prevent money or clawbacks exceeding their
-- source, and derive proportional credit clawback at the canonical six decimals.
CREATE FUNCTION bursar.check_refund_bounds()
RETURNS trigger
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_payment uuid;
    v_grant_payment uuid;
    v_original bigint;
    v_refund_amount bigint;
    -- sum(bigint) returns numeric. Keep the accumulator widened so adversarial
    -- row counts reach the intended business-bound exception, not bigint 22003.
    v_refunded numeric;
    v_payment_provider text;
    v_payment_environment text;
    v_payment_currency text;
    v_grant_credits numeric;
    v_clawed_back numeric;
    v_allocated_minor numeric;
BEGIN
    IF TG_TABLE_NAME = 'billing_refunds' THEN
        SELECT
            amount_minor::numeric + tax_minor::numeric,
            provider,
            provider_environment,
            currency
        INTO
            v_original,
            v_payment_provider,
            v_payment_environment,
            v_payment_currency
        FROM bursar.billing_payments
        WHERE tenant_id = NEW.tenant_id AND id = NEW.payment_id
        FOR UPDATE;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'refund payment missing'
                USING ERRCODE = '23503';
        END IF;

        IF NEW.provider <> v_payment_provider
           OR NEW.provider_environment <> v_payment_environment
           OR NEW.currency <> v_payment_currency
        THEN
            RAISE EXCEPTION 'refund payment mismatch'
                USING ERRCODE = '23514';
        END IF;

        SELECT COALESCE(sum(amount_minor), 0)
        INTO v_refunded
        FROM bursar.billing_refunds
        WHERE tenant_id = NEW.tenant_id AND payment_id = NEW.payment_id
          AND status NOT IN ('failed', 'canceled')
          AND (
              (
                  TG_OP = 'UPDATE'
                  AND id <> NEW.id
              )
              OR (
                  -- BEFORE INSERT runs before ON CONFLICT. Exclude the
                  -- provider identity that the atomic upsert will reconcile,
                  -- while still counting every independent refund.
                  TG_OP = 'INSERT'
                  AND ROW(
                      provider,
                      provider_environment,
                      provider_refund_id
                  ) IS DISTINCT FROM ROW(
                      NEW.provider,
                      NEW.provider_environment,
                      NEW.provider_refund_id
                  )
              )
          );

        IF NEW.status NOT IN ('failed', 'canceled')
           AND v_refunded + NEW.amount_minor > v_original THEN
            RAISE EXCEPTION 'refund exceeds payment'
                USING ERRCODE = '23514';
        END IF;
    ELSE
        IF TG_OP = 'UPDATE' THEN
            IF ROW(NEW.refund_id, NEW.grant_id, NEW.amount_minor, NEW.credit_amount)
               IS DISTINCT FROM ROW(OLD.refund_id, OLD.grant_id, OLD.amount_minor, OLD.credit_amount)
            THEN
                RAISE EXCEPTION 'refund allocation is immutable' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END IF;
        SELECT payment_id, amount_minor
        INTO v_payment, v_refund_amount
        FROM bursar.billing_refunds
        WHERE tenant_id = NEW.tenant_id AND id = NEW.refund_id
        FOR UPDATE;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'refund missing' USING ERRCODE = '23503';
        END IF;

        SELECT payment_id, configured_credits * quantity
        INTO v_grant_payment, v_grant_credits
        FROM bursar.billing_credit_grants
        WHERE tenant_id = NEW.tenant_id AND id = NEW.grant_id;

        IF NOT FOUND OR v_grant_payment IS DISTINCT FROM v_payment THEN
            RAISE EXCEPTION 'refund grant payment mismatch'
                USING ERRCODE = '23514';
        END IF;

        -- One immutable grant per payment. Serialize cumulative rounding
        -- on the same payment lock as the refund bounds check above.
        SELECT amount_minor::numeric + tax_minor::numeric
        INTO v_original
        FROM bursar.billing_payments
        WHERE tenant_id = NEW.tenant_id AND id = v_payment
        FOR UPDATE;

        IF v_original <= 0 THEN
            RAISE EXCEPTION 'refund credit rate unavailable'
                USING ERRCODE = '23514';
        END IF;

        IF NEW.amount_minor > v_refund_amount THEN
            RAISE EXCEPTION 'refund grant exceeds refund'
                USING ERRCODE = '23514';
        END IF;

        SELECT COALESCE(sum(amount_minor), 0), COALESCE(sum(credit_amount), 0)
        INTO v_allocated_minor, v_clawed_back
        FROM bursar.billing_refund_grants
        WHERE tenant_id = NEW.tenant_id AND grant_id = NEW.grant_id
          AND refund_id <> NEW.refund_id;

        NEW.credit_amount := round(
            (v_allocated_minor + NEW.amount_minor) * v_grant_credits / v_original,
            6
        ) - v_clawed_back;

        IF NEW.credit_amount < 0 THEN
            RAISE EXCEPTION 'refund credit amount is negative'
                USING ERRCODE = '23514';
        END IF;

        IF v_clawed_back + NEW.credit_amount > v_grant_credits THEN
            RAISE EXCEPTION 'refund grant exceeds original grant'
                USING ERRCODE = '23514';
        END IF;
    END IF;

    RETURN NEW;
END
$$;

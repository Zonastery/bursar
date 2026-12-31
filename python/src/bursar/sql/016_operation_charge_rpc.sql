-- Migration: 016_operation_charge_rpc.sql
-- Purpose: Orchestrate plan-aware operation charging and quota attribution.
-- Depends on: 009_credit_account_rpc.sql, 010_usage_charge_rpc.sql, and policy,
--   allowance, quota, and lease helpers through 015_policy_window_rpc.sql.
-- Security: SECURITY DEFINER binds through the tenant account, locks it before
--   admission, and delegates all ledger mutation to the canonical posting RPCs.

-- Both modes lock the same account and share one idempotency key space.
-- Record-only requests stop before admission and ledger posting.
CREATE FUNCTION bursar.post_usage(
    p_subject_id uuid,
    p_operation text,
    p_requested numeric,
    p_idempotency_key text,
    p_billing_disposition text,
    p_feature text DEFAULT null,
    p_model text DEFAULT null,
    p_region text DEFAULT null,
    p_metadata jsonb DEFAULT '{}'::jsonb,
    p_measures jsonb DEFAULT '{}'::jsonb,
    p_dimensions jsonb DEFAULT '{}'::jsonb,
    p_expected_plan_id uuid DEFAULT null,
    p_expected_revision_no bigint DEFAULT null
)
RETURNS TABLE (
    charge_id uuid,
    requested numeric,
    ledger_entry_id uuid,
    charged numeric,
    allowance_covered numeric,
    replayed boolean,
    error_code text,
    balance_after numeric,
    bucket_breakdown jsonb
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_account uuid;
    v_receipt bursar.credit_usage_charges;
    v_digest bytea;
    v_backend text;
    v_dimensions jsonb;
    v_record_only boolean := p_billing_disposition = 'record_only';
    v_assignment record;
    v_plan bursar.catalog_plans;
    v_free numeric;
    v_allowance_requested numeric;
    v_event_at timestamptz;
    v_allowance_window_id uuid;
    v_quote_revision uuid;
    v_negative_requested boolean := p_requested < 0;
BEGIN
    requested := 0;
    charged := 0;
    allowance_covered := 0;
    replayed := false;
    p_requested := round(p_requested, 6);

    p_metadata := COALESCE(p_metadata, '{}'::jsonb);
    p_measures := COALESCE(p_measures, '{}'::jsonb);
    p_dimensions := COALESCE(p_dimensions, '{}'::jsonb);
    v_dimensions := p_dimensions;
    IF v_record_only THEN
        v_backend := bursar.check_usage_backend();
        v_dimensions := p_dimensions || jsonb_strip_nulls(jsonb_build_object('model', p_model, 'region', p_region));
    END IF;

    IF p_subject_id IS NULL
       OR p_billing_disposition IS NULL OR p_billing_disposition NOT IN ('billable', 'record_only')
       OR p_requested IS NULL
       OR NOT bursar.is_credit_numeric(p_requested)
       OR v_negative_requested
       OR NOT bursar.is_nonempty_bounded_text(p_operation, 255)
       OR NOT bursar.is_nonempty_bounded_text(p_idempotency_key, 255)
       OR (p_feature IS NOT NULL AND NOT bursar.is_nonempty_bounded_text(p_feature, 255))
       OR (p_model IS NOT NULL AND NOT bursar.is_nonempty_bounded_text(p_model, 255))
       OR (p_region IS NOT NULL AND NOT bursar.is_nonempty_bounded_text(p_region, 255))
       OR NOT bursar.is_bounded_json_object(p_metadata, 1048576)
       OR NOT bursar.valid_measure_object(p_measures, 16384)
       OR NOT bursar.valid_dimension_object(v_dimensions, 65536)
    THEN
        error_code := 'invalid_request';
        RETURN NEXT;
        RETURN;
    END IF;

    -- Activation takes the same tenant lock before scheduling plan rollout.
    -- Guarded quotes take it before the account lock to preserve lock order.
    IF p_expected_revision_no IS NOT NULL THEN
        PERFORM pg_advisory_xact_lock_shared(hashtextextended(
            'bursar.tenant:' || bursar.require_tenant_id()::text || ':catalog.active', 0
        ));
    END IF;

    -- account_for_subject locks the account before replay or admission.
    v_account := bursar.account_for_subject(p_subject_id);

    -- A retry must depend only on the original receipt and caller input.
    -- Plan rollouts may have moved the allowance window to another revision.
    SELECT * INTO v_receipt
    FROM bursar.credit_usage_charges AS c
    WHERE c.account_id = v_account AND c.idempotency_key = p_idempotency_key
    FOR UPDATE;

    IF FOUND AND (
        v_receipt.billing_disposition <> p_billing_disposition OR v_receipt.requested <> p_requested
    ) THEN
        error_code := 'idempotency_conflict';
        RETURN NEXT;
        RETURN;
    END IF;

    IF v_record_only THEN
        v_digest := pg_catalog.sha256(convert_to(jsonb_build_object(
            'billing_disposition', 'record_only',
            'operation', p_operation,
            'requested', bursar.digest_numeric_text(p_requested),
            'feature', p_feature,
            'model', p_model,
            'region', p_region,
            'measures', p_measures,
            'dimensions', p_dimensions,
            'metadata', p_metadata
        )::text, 'UTF8'));
        IF v_receipt.id IS NOT NULL THEN
            IF v_receipt.request_digest <> v_digest THEN
                error_code := 'idempotency_conflict';
            ELSE
                charge_id := v_receipt.id;
                requested := v_receipt.requested;
                replayed := true;
            END IF;
            RETURN NEXT;
            RETURN;
        END IF;
    END IF;

    IF v_receipt.id IS NULL AND EXISTS (
        SELECT 1 FROM bursar.cancelled_charge_keys AS cancelled
        WHERE cancelled.account_id = v_account AND cancelled.idempotency_key = p_idempotency_key
    ) THEN
        error_code := 'operation_cancelled';
        RETURN NEXT;
        RETURN;
    END IF;

    IF v_receipt.id IS NULL THEN
        v_event_at := clock_timestamp();
        SELECT a.starts_at, plan AS policy INTO v_assignment
        FROM bursar.account_plan_assignments AS a
        JOIN bursar.catalog_plans AS plan
          ON plan.id = a.plan_id AND plan.catalog_revision_id = a.catalog_revision_id
        WHERE a.account_id = v_account
          AND a.starts_at <= v_event_at AND (a.ends_at IS NULL OR a.ends_at > v_event_at)
        FOR SHARE OF a;
        v_plan := v_assignment.policy;

        IF p_expected_revision_no IS NOT NULL THEN
            SELECT revision.id INTO v_quote_revision
            FROM bursar.catalog_revisions AS revision
            WHERE revision.revision_no = p_expected_revision_no
              AND (revision.id = v_plan.catalog_revision_id
                   OR (v_plan.id IS NULL AND revision.status = 'active'));
            IF NOT FOUND OR v_plan.id IS DISTINCT FROM p_expected_plan_id THEN
                RAISE EXCEPTION 'stale_quote' USING ERRCODE = 'PZ003';
            END IF;
            IF v_plan.id IS NOT NULL THEN
                v_quote_revision := NULL;
            END IF;
        END IF;

        -- A record-only receipt shares the quote and replay fences. It never
        -- reserves allowance, admits quota usage, or posts a ledger debit.
        IF v_record_only THEN
            PERFORM set_config('bursar.mutation_context', 'internal', true);
            INSERT INTO bursar.credit_usage_charges(
                account_id, operation, event_at, requested, charged, allowance_requested, allowance_covered,
                billing_disposition, catalog_revision_id, plan_id, rate_card_key, idempotency_key, request_digest
            ) VALUES (
                v_account, p_operation, v_event_at, p_requested, 0, 0, 0,
                'record_only', COALESCE(v_plan.catalog_revision_id, v_quote_revision),
                v_plan.id, v_plan.rate_card, p_idempotency_key, v_digest
            ) RETURNING * INTO v_receipt;
            PERFORM bursar.persist_usage_payload(
                v_receipt, p_subject_id, v_backend, p_feature, p_model, p_region, p_measures, v_dimensions, p_metadata
            );
            charge_id := v_receipt.id;
            requested := v_receipt.requested;
            RETURN NEXT;
            RETURN;
        END IF;

        SELECT admission.window_id, admission.covered, admission.error_code
        INTO STRICT v_allowance_window_id, v_free, error_code
        FROM bursar.admit_operation(
            v_account, v_plan, v_assignment.starts_at, p_operation, p_feature,
            p_measures, p_idempotency_key, p_requested, v_event_at
        ) AS admission;
        IF error_code IS NOT NULL THEN
            RETURN NEXT;
            RETURN;
        END IF;
        v_allowance_requested := v_free;
    ELSE
        v_allowance_requested := v_receipt.allowance_requested;
        v_free := v_receipt.allowance_covered;
        v_event_at := v_receipt.event_at;
        IF v_receipt.plan_id IS NULL THEN
            v_quote_revision := v_receipt.catalog_revision_id;
        END IF;
    END IF;

    SELECT *
    INTO STRICT charge_id, ledger_entry_id, charged, allowance_covered, replayed, error_code
    FROM bursar.charge_usage(
        p_subject_id, p_operation, p_requested, p_idempotency_key,
        p_feature, p_model, p_region, v_free, p_metadata, v_allowance_requested,
        p_catalog_revision_id => v_quote_revision,
        p_event_at => v_event_at,
        p_measures => p_measures,
        p_dimensions => p_dimensions,
        p_allowance_window_id => v_allowance_window_id
    );

    IF v_plan.id IS NOT NULL AND error_code IS NULL AND NOT replayed THEN
        -- The account and window locks are still held. Charge only this plan's
        -- exact window, and only after the remaining debit has succeeded.
        IF v_allowance_window_id IS NOT NULL AND v_free > 0 THEN
            UPDATE bursar.allowance_windows
            SET consumed = consumed + v_free
            WHERE id = v_allowance_window_id;
        END IF;

        PERFORM bursar.record_operation_quotas(
            v_account,
            v_plan.id,
            v_plan.catalog_revision_id,
            v_plan.plan_key,
            v_assignment.starts_at,
            p_operation,
            p_measures,
            charge_id,
            p_idempotency_key,
            v_event_at,
            jsonb_build_object(
                'usage_charge_id', charge_id,
                'source', 'usage_charge'
            )
        );
    END IF;

    IF error_code IS NULL THEN
        requested := p_requested;
        SELECT details.balance_after, details.bucket_breakdown
        INTO STRICT balance_after, bucket_breakdown
        FROM bursar.usage_receipt_details(v_account, charge_id) AS details;
    END IF;
    RETURN NEXT;
END
$$;

-- Fence a missing charge against late posting, or report an existing receipt.
CREATE FUNCTION bursar.cancel_missing_charge(p_subject_id uuid, p_idempotency_key text)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_account uuid;
BEGIN
    IF p_subject_id IS NULL OR p_idempotency_key IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_idempotency_key, 255) THEN
        RAISE EXCEPTION 'invalid charge cancellation request' USING ERRCODE = '22023';
    END IF;
    v_account := bursar.account_for_subject(p_subject_id);
    IF EXISTS (SELECT 1 FROM bursar.credit_usage_charges
        WHERE account_id = v_account AND idempotency_key = p_idempotency_key) THEN
        RETURN 'recorded';
    END IF;
    INSERT INTO bursar.cancelled_charge_keys (account_id, idempotency_key)
    VALUES (v_account, p_idempotency_key) ON CONFLICT DO NOTHING;
    RETURN 'cancelled';
END
$$;

COMMENT ON FUNCTION bursar.cancel_missing_charge(uuid, text) IS
'Atomically fences a missing charge or reports a recorded charge; safe to repeat.';

-- Reverse one failed billable operation. The immutable reversal receipt fences
-- retries while the account lock serializes refunds, quota and allowance changes.
CREATE FUNCTION bursar.reverse_usage_charge(
    p_subject_id uuid,
    p_charge_id uuid,
    p_idempotency_key text,
    p_reason text DEFAULT null,
    p_metadata jsonb DEFAULT '{}'::jsonb
)
RETURNS TABLE (
    reversal_id uuid,
    refund_entry_id uuid,
    refunded_amount numeric,
    allowance_restored numeric,
    replayed boolean,
    error_code text
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    v_account uuid;
    v_charge bursar.credit_usage_charges;
    v_existing bursar.usage_charge_reversals;
    v_digest bytea;
    v_refund record;
    v_correct_quota boolean := true;
BEGIN
    replayed := false;
    IF p_subject_id IS NULL OR p_charge_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_idempotency_key, 255)
       OR (p_reason IS NOT NULL AND NOT bursar.is_nonempty_bounded_text(p_reason, 255))
       OR NOT bursar.is_bounded_json_object(COALESCE(p_metadata, '{}'::jsonb), 16384)
    THEN
        error_code := 'invalid_request'; RETURN NEXT; RETURN;
    END IF;

    v_account := bursar.account_for_subject(p_subject_id, false);
    SELECT * INTO v_charge FROM bursar.credit_usage_charges
    WHERE id = p_charge_id AND account_id = v_account;
    IF NOT FOUND THEN
        error_code := 'missing_charge'; RETURN NEXT; RETURN;
    END IF;
    IF v_charge.billing_disposition <> 'billable' THEN
        error_code := 'not_billable'; RETURN NEXT; RETURN;
    END IF;
    v_digest := pg_catalog.sha256(convert_to(jsonb_build_object(
        'charge_id', p_charge_id, 'reason', p_reason, 'metadata', COALESCE(p_metadata, '{}'::jsonb)
    )::text, 'UTF8'));
    SELECT * INTO v_existing FROM bursar.usage_charge_reversals
    WHERE account_id = v_account AND (charge_id = p_charge_id OR idempotency_key = p_idempotency_key)
    ORDER BY (charge_id = p_charge_id) DESC LIMIT 1;
    IF FOUND THEN
        IF v_existing.charge_id <> p_charge_id OR v_existing.idempotency_key <> p_idempotency_key
           OR v_existing.request_digest <> v_digest THEN
            error_code := 'idempotency_conflict'; RETURN NEXT; RETURN;
        END IF;
        reversal_id := v_existing.id; refund_entry_id := v_existing.refund_entry_id;
        refunded_amount := v_existing.refunded_amount; allowance_restored := v_existing.allowance_restored;
        replayed := true; RETURN NEXT; RETURN;
    END IF;

    refunded_amount := 0;
    allowance_restored := v_charge.allowance_covered;
    IF v_charge.ledger_entry_id IS NOT NULL THEN
        SELECT * INTO STRICT v_refund FROM bursar.refund_credit_by_entry(
            v_charge.ledger_entry_id, NULL, 'usage-reversal:' || v_charge.id::text, p_reason, p_metadata
        );
        IF v_refund.error_code IS NOT NULL AND v_refund.error_code <> 'nothing_to_refund' THEN
            error_code := v_refund.error_code; RETURN NEXT; RETURN;
        END IF;
        IF v_refund.error_code IS NULL THEN
            refund_entry_id := v_refund.entry_id;
            refunded_amount := v_refund.amount;
            v_correct_quota := false;
        END IF;
    END IF;

    IF v_charge.allowance_window_id IS NOT NULL AND v_charge.allowance_covered > 0 THEN
        UPDATE bursar.allowance_windows SET consumed = consumed - v_charge.allowance_covered
        WHERE id = v_charge.allowance_window_id AND account_id = v_account
          AND consumed >= v_charge.allowance_covered;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'original allowance window is inconsistent' USING ERRCODE = '23514';
        END IF;
    END IF;

    -- Full ledger refunds may already have corrected quota; this also covers
    -- allowance-only charges and prior administrative full refunds.
    IF v_correct_quota THEN
        PERFORM bursar.reverse_charge_quotas(p_charge_id);
    END IF;

    INSERT INTO bursar.usage_charge_reversals (
        account_id, charge_id, idempotency_key, request_digest, refund_entry_id, reason, metadata, refunded_amount, allowance_restored
    ) VALUES (
        v_account, p_charge_id, p_idempotency_key, v_digest, refund_entry_id, p_reason, COALESCE(p_metadata, '{}'::jsonb), refunded_amount, allowance_restored
    ) RETURNING id INTO reversal_id;
    RETURN NEXT;
END
$$;

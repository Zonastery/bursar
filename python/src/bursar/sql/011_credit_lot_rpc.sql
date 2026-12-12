-- Migration: 011_credit_lot_rpc.sql
-- Purpose: Mutate credit lots, expire or revoke sources, and restore refunds.
-- Depends on: Lot/ledger schema through 007_indexes.sql plus 008_catalog_rpc.sql
--   and 009_credit_account_rpc.sql.
-- Security: SECURITY DEFINER RPCs remain tenant-bound, acquire account locks
--   before lot/source locks, and use transaction-local internal mutation context.

-- Mutate credit lots, revoke sources, and restore refunds.

-- Lock the tenant account before the selected lot and its source rows, then post
-- one exact debit and allocation chain under internal mutation context. The
-- idempotency digest makes an identical retry return the original ledger entry
-- while a divergent request fails before any balance mutation.

CREATE FUNCTION bursar.targeted_lot_debit(
    p_lot_id uuid,
    p_kind bursar.ledger_entry_kind,
    p_amount numeric,
    p_idempotency_key text,
    p_reference_entry_id uuid DEFAULT NULL
)
RETURNS uuid
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_lot bursar.credit_lots;
    v_account_id uuid;
    v_balance numeric;
    v_entry uuid;
    v_old bursar.credit_ledger_entries;
    v_digest bytea;
    v_allocation_id bigint;
BEGIN
    p_amount := round(p_amount, 6);

    IF p_kind IS NULL
       OR p_kind NOT IN ('expiry', 'revocation')
       OR p_amount IS NULL
       OR NOT bursar.is_credit_numeric(p_amount)
       OR p_amount <= 0
       OR NOT bursar.is_nonempty_bounded_text(p_idempotency_key, 255)
    THEN
        RAISE EXCEPTION 'invalid_targeted_debit'
            USING ERRCODE = '22023';
    END IF;

    SELECT account_id
    INTO v_account_id
    FROM bursar.credit_lots
    WHERE id = p_lot_id;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'lot_unavailable' USING ERRCODE = '22023';
    END IF;

    SELECT balance
    INTO v_balance
    FROM bursar.credit_accounts
    WHERE id = v_account_id
    FOR UPDATE;

    v_digest := pg_catalog.sha256(
        convert_to(
            jsonb_build_object(
                'lot_id', p_lot_id,
                'kind', p_kind::text,
                'reference_entry_id', p_reference_entry_id,
                'amount', bursar.digest_numeric_text(p_amount)
            )::text,
            'UTF8'
        )
    );

    SELECT *
    INTO v_old
    FROM bursar.credit_ledger_entries
    WHERE account_id = v_account_id
      AND idempotency_key = p_idempotency_key;

    IF FOUND THEN
        IF v_old.request_digest <> v_digest THEN
            RAISE EXCEPTION 'idempotency_conflict'
                USING ERRCODE = '23505';
        END IF;
        RETURN v_old.id;
    END IF;

    SELECT *
    INTO v_lot
    FROM bursar.credit_lots
    WHERE id = p_lot_id
      AND account_id = v_account_id
    FOR UPDATE;

    IF NOT FOUND OR v_lot.granted - v_lot.consumed < p_amount THEN
        RAISE EXCEPTION 'lot_unavailable' USING ERRCODE = '22023';
    END IF;

    IF NOT bursar.is_credit_numeric(v_balance - p_amount) THEN
        RAISE EXCEPTION 'balance_out_of_range'
            USING ERRCODE = '22003';
    END IF;

    PERFORM set_config('bursar.mutation_context', 'internal', true);

    INSERT INTO bursar.credit_ledger_entries(
        account_id,
        kind,
        amount,
        balance_after,
        reference_entry_id,
        catalog_revision_id,
        idempotency_key,
        request_digest,
        operation,
        metadata
    )
    VALUES (
        v_lot.account_id,
        p_kind,
        -p_amount,
        v_balance - p_amount,
        p_reference_entry_id,
        v_lot.catalog_revision_id,
        p_idempotency_key,
        v_digest,
        p_kind::text,
        jsonb_build_object('lot_id', p_lot_id)
    )
    RETURNING id INTO v_entry;

    UPDATE bursar.credit_accounts
    SET balance = balance - p_amount,
        version = version + 1
    WHERE id = v_lot.account_id;

    UPDATE bursar.credit_lots
    SET consumed = consumed + p_amount
    WHERE id = p_lot_id;

    INSERT INTO bursar.credit_lot_allocations(
        debit_entry_id,
        lot_id,
        amount,
        allocation_kind
    )
    VALUES (
        v_entry,
        p_lot_id,
        p_amount,
        p_kind::text
    )
    RETURNING id INTO v_allocation_id;

    PERFORM bursar.allocate_lot_sources(p_lot_id, v_allocation_id, p_amount);

    RETURN v_entry;
END
$$;

-- Claw back one positive source entry while preserving its lot-source lineage.
-- Account-first locking serializes refunds and spending; exact source limits and
-- request digests yield stable replay, conflict, or over-clawback outcomes, with
-- any excess over the source's remaining credits becoming refund debt.
CREATE FUNCTION bursar.clawback_credit_source(
    p_source_entry_id uuid,
    p_amount numeric,
    p_idempotency_key text,
    p_metadata jsonb DEFAULT '{}'::jsonb
)
RETURNS TABLE (
    entry_id uuid,
    balance_after numeric,
    replayed boolean,
    error_code text
)
LANGUAGE plpgsql
SET search_path TO ''
AS $$
DECLARE
    v_source_entry bursar.credit_ledger_entries;
    v_existing bursar.credit_ledger_entries;
    v_lot_source bursar.credit_lot_sources;
    v_balance numeric;
    v_digest bytea;
    v_entry uuid;
    v_previously_clawed_back numeric;
    v_source_consumed numeric;
    v_source_available numeric := 0;
    v_lot_available numeric := 0;
    v_take numeric := 0;
    v_allocation_id bigint;
BEGIN
    p_amount := round(p_amount, 6);

    IF p_source_entry_id IS NULL
       OR p_amount IS NULL
       OR NOT bursar.is_credit_numeric(p_amount)
       OR p_amount <= 0
       OR NOT bursar.is_nonempty_bounded_text(p_idempotency_key, 255)
       OR NOT bursar.is_bounded_json_object(
           COALESCE(p_metadata, '{}'::jsonb),
           16384
       )
    THEN
        RETURN QUERY
        SELECT NULL::uuid, NULL::numeric, false, 'invalid_request';
        RETURN;
    END IF;

    SELECT *
    INTO v_source_entry
    FROM bursar.credit_ledger_entries
    WHERE id = p_source_entry_id
      AND amount > 0
      AND kind IN ('grant', 'purchase', 'refund', 'adjustment');

    IF NOT FOUND THEN
        RETURN QUERY
        SELECT NULL::uuid, NULL::numeric, false, 'missing_credit_source';
        RETURN;
    END IF;

    SELECT balance
    INTO v_balance
    FROM bursar.credit_accounts
    WHERE id = v_source_entry.account_id
    FOR UPDATE;

    v_digest := pg_catalog.sha256(
        convert_to(
            jsonb_build_object(
                'source_entry_id', p_source_entry_id,
                'amount', bursar.digest_numeric_text(p_amount),
                'metadata', COALESCE(p_metadata, '{}'::jsonb)
            )::text,
            'UTF8'
        )
    );

    SELECT *
    INTO v_existing
    FROM bursar.credit_ledger_entries
    WHERE account_id = v_source_entry.account_id
      AND idempotency_key = p_idempotency_key;

    IF FOUND THEN
        IF v_existing.kind = 'refund_clawback'
           AND v_existing.reference_entry_id = p_source_entry_id
           AND v_existing.request_digest = v_digest
        THEN
            RETURN QUERY
            SELECT
                v_existing.id,
                v_existing.balance_after::numeric,
                true,
                NULL::text;
        ELSE
            RETURN QUERY
            SELECT NULL::uuid, NULL::numeric, false, 'idempotency_conflict';
        END IF;
        RETURN;
    END IF;

    SELECT COALESCE(sum(-entry.amount), 0)
    INTO v_previously_clawed_back
    FROM bursar.credit_ledger_entries AS entry
    WHERE entry.reference_entry_id = p_source_entry_id
      AND entry.kind = 'refund_clawback';

    IF v_previously_clawed_back + p_amount > v_source_entry.amount THEN
        RETURN QUERY
        SELECT
            NULL::uuid,
            v_balance,
            false,
            'clawback_exceeds_credit_source';
        RETURN;
    END IF;

    IF NOT bursar.is_credit_numeric(v_balance - p_amount) THEN
        RETURN QUERY
        SELECT NULL::uuid, v_balance, false, 'balance_out_of_range';
        RETURN;
    END IF;

    SELECT source.*
    INTO v_lot_source
    FROM bursar.credit_lot_sources AS source
    WHERE source.ledger_entry_id = p_source_entry_id
    FOR UPDATE;

    IF FOUND THEN
        PERFORM 1
        FROM bursar.credit_lots
        WHERE id = v_lot_source.lot_id
        FOR UPDATE;

        -- Avoid multiplying allocations when they have multiple restoration
        -- rows by calculating the two aggregates independently.
        SELECT
            COALESCE((
                SELECT sum(source_allocation.amount)
                FROM bursar.credit_lot_source_allocations
                    AS source_allocation
                WHERE source_allocation.lot_source_id = v_lot_source.id
            ), 0)
            - COALESCE((
                SELECT sum(source_restoration.amount)
                FROM bursar.credit_lot_source_restorations
                    AS source_restoration
                JOIN bursar.credit_lot_source_allocations
                    AS source_allocation
                  ON source_allocation.id =
                     source_restoration.source_allocation_id
                WHERE source_allocation.lot_source_id = v_lot_source.id
            ), 0)
        INTO v_source_consumed;

        SELECT granted - consumed
        INTO v_lot_available
        FROM bursar.credit_lots
        WHERE id = v_lot_source.lot_id;

        v_source_available := GREATEST(
            v_lot_source.amount - v_source_consumed,
            0
        );
        v_take := LEAST(
            p_amount,
            v_source_available,
            v_lot_available
        );
    END IF;

    PERFORM set_config('bursar.mutation_context', 'internal', true);

    INSERT INTO bursar.credit_ledger_entries(
        account_id,
        kind,
        amount,
        balance_after,
        reference_entry_id,
        catalog_revision_id,
        idempotency_key,
        request_digest,
        operation,
        metadata
    )
    VALUES (
        v_source_entry.account_id,
        'refund_clawback',
        -p_amount,
        v_balance - p_amount,
        p_source_entry_id,
        v_source_entry.catalog_revision_id,
        p_idempotency_key,
        v_digest,
        'billing_refund_clawback',
        COALESCE(p_metadata, '{}'::jsonb)
    )
    RETURNING id, credit_ledger_entries.balance_after
    INTO v_entry, v_balance;

    UPDATE bursar.credit_accounts
    SET balance = v_balance,
        version = version + 1
    WHERE id = v_source_entry.account_id;

    IF v_take > 0 THEN
        UPDATE bursar.credit_lots
        SET consumed = consumed + v_take
        WHERE id = v_lot_source.lot_id;

        INSERT INTO bursar.credit_lot_allocations(
            debit_entry_id,
            lot_id,
            amount,
            allocation_kind
        )
        VALUES (
            v_entry,
            v_lot_source.lot_id,
            v_take,
            'clawback'
        )
        RETURNING id INTO v_allocation_id;

        INSERT INTO bursar.credit_lot_source_allocations(
            lot_allocation_id,
            lot_source_id,
            amount
        )
        VALUES (
            v_allocation_id,
            v_lot_source.id,
            v_take
        );
    END IF;

    RETURN QUERY
    SELECT v_entry, v_balance, false, NULL::text;
END
$$;

-- 2. Expiry and revocation

-- Select due tenant lots in deterministic order and, for mutation runs, claim
-- each account with SKIP LOCKED before invoking the idempotent targeted debit.
-- Dry runs are read-only projections; repeated sweeps reuse each lot's expiry key.
CREATE FUNCTION bursar.sweep_expired_lots(
    p_limit integer DEFAULT 100,
    p_subject_id uuid DEFAULT NULL,
    p_dry_run boolean DEFAULT FALSE
)
RETURNS TABLE (
    expired_count integer,
    expired_amount numeric,
    expired_by_bucket jsonb
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_count integer := 0;
    v_amount numeric := 0;
    v_by_bucket jsonb := '{}'::jsonb;
    lot_row record;
    v_expiry_amount numeric;
BEGIN
    IF p_limit IS NULL
       OR p_limit < 1
       OR p_limit > 1000
       OR p_dry_run IS NULL
    THEN
        RAISE EXCEPTION 'invalid_sweep_request'
            USING ERRCODE = '22023';
    END IF;

    IF p_dry_run THEN
        WITH candidates AS (
            SELECT
                lot.bucket_key,
                lot.granted - lot.consumed AS amount
            FROM bursar.credit_lots AS lot
            JOIN bursar.credit_accounts AS account
              ON account.id = lot.account_id
            WHERE lot.expires_at <= now()
              AND lot.consumed < lot.granted
              AND (
                  p_subject_id IS NULL
                  OR (
                      account.subject_id = p_subject_id
                      AND account.account_kind = 'personal'
                  )
              )
            ORDER BY lot.expires_at, lot.id
            LIMIT p_limit
        ),
        bucket_totals AS (
            SELECT bucket_key, sum(amount) AS amount
            FROM candidates
            GROUP BY bucket_key
        )
        SELECT
            (SELECT count(*)::integer FROM candidates),
            COALESCE((SELECT sum(amount) FROM candidates), 0),
            COALESCE(
                (
                    SELECT jsonb_object_agg(
                        bucket_key,
                        amount::text
                        ORDER BY bucket_key
                    )
                    FROM bucket_totals
                ),
                '{}'::jsonb
            )
        INTO v_count, v_amount, v_by_bucket;

        RETURN QUERY SELECT v_count, v_amount, v_by_bucket;
        RETURN;
    END IF;

    FOR lot_row IN
        SELECT
            lot.id,
            lot.account_id,
            lot.bucket_key
        FROM bursar.credit_lots AS lot
        JOIN bursar.credit_accounts AS account
          ON account.id = lot.account_id
        WHERE lot.expires_at <= now()
          AND lot.consumed < lot.granted
          AND (
              p_subject_id IS NULL
              OR (
                  account.subject_id = p_subject_id
                  AND account.account_kind = 'personal'
              )
          )
        ORDER BY lot.expires_at, lot.id
        LIMIT p_limit
    LOOP
        PERFORM 1
        FROM bursar.credit_accounts
        WHERE id = lot_row.account_id
        FOR UPDATE SKIP LOCKED;

        IF NOT FOUND THEN
            CONTINUE;
        END IF;

        SELECT granted - consumed
        INTO v_expiry_amount
        FROM bursar.credit_lots
        WHERE id = lot_row.id
          AND expires_at <= now()
          AND consumed < granted;

        IF NOT FOUND THEN
            CONTINUE;
        END IF;

        PERFORM bursar.targeted_lot_debit(
            lot_row.id,
            'expiry',
            v_expiry_amount,
            'expiry:' || lot_row.id::text
        );

        v_count := v_count + 1;
        v_amount := v_amount + v_expiry_amount;
        v_by_bucket := jsonb_set(
            v_by_bucket,
            ARRAY[lot_row.bucket_key],
            to_jsonb((
                COALESCE(
                    (v_by_bucket->>lot_row.bucket_key)::numeric,
                    0
                ) + v_expiry_amount
            )::text),
            true
        );
    END LOOP;

    RETURN QUERY SELECT v_count, v_amount, v_by_bucket;
END
$$;

-- 3. Source-preserving refunds

-- Resolve replay and the remaining refundable amount under one account lock.
-- Restore lots and their sources in reverse spend order. Only a full refund
-- reverses measured quota usage.
CREATE FUNCTION bursar.refund_credit_by_entry(
    p_original_entry_id uuid,
    p_amount numeric,
    p_idempotency_key text,
    p_reason text DEFAULT NULL,
    p_metadata jsonb DEFAULT '{}'::jsonb
)
RETURNS TABLE (
    entry_id uuid,
    subject_id uuid,
    amount numeric,
    balance_after numeric,
    replayed boolean,
    error_code text
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_original record;
    v_subject_id uuid;
    v_account uuid;
    v_balance numeric;
    v_entry uuid;
    v_existing bursar.credit_ledger_entries;
    v_refund_amount numeric;
    v_refunded numeric;
    v_request_digest bytea;
    v_quota_event record;
    v_correction_event_id uuid;
    v_remaining numeric;
    v_take numeric;
    v_restored numeric;
    allocation_row record;
    v_revision uuid;
    v_bucket bursar.catalog_buckets;
    v_expiry timestamptz;
    v_new_lot uuid;
    v_lot_restoration_id uuid;
    source_allocation_row record;
    v_source_restored numeric;
    v_source_restore numeric;
    v_restore_remaining numeric;
BEGIN
    p_amount := round(p_amount, 6);

    IF p_original_entry_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_idempotency_key, 255)
       OR (p_reason IS NOT NULL AND NOT bursar.is_nonempty_bounded_text(p_reason, 255))
       OR NOT bursar.is_bounded_json_object(
           COALESCE(p_metadata, '{}'::jsonb),
           16384
       )
       OR (p_amount IS NOT NULL AND (
           NOT bursar.is_credit_numeric(p_amount) OR p_amount <= 0
       ))
    THEN
        RETURN QUERY
        SELECT
            NULL::uuid,
            NULL::uuid,
            NULL::numeric,
            NULL::numeric,
            false,
            'invalid_request';
        RETURN;
    END IF;

    SELECT entry.account_id, entry.amount, entry.catalog_revision_id, account.subject_id
    INTO v_original
    FROM bursar.credit_ledger_entries AS entry
    JOIN bursar.credit_accounts AS account ON account.id = entry.account_id
    WHERE entry.id = p_original_entry_id
      AND account.account_kind = 'personal'
      AND entry.amount < 0
      AND entry.kind IN ('usage', 'reservation', 'adjustment');

    IF NOT FOUND THEN
        RETURN QUERY
        SELECT
            NULL::uuid,
            NULL::uuid,
            NULL::numeric,
            NULL::numeric,
            false,
            'missing_original';
        RETURN;
    END IF;

    -- Preserve subject-before-account lock order. All postings for this
    -- personal account serialize here, including concurrent full refunds.
    v_subject_id := v_original.subject_id;
    v_account := bursar.account_for_subject(v_subject_id);
    SELECT account.balance INTO v_balance
    FROM bursar.credit_accounts AS account
    WHERE account.id = v_account AND account.id = v_original.account_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'original entry account is missing' USING ERRCODE = '23503';
    END IF;

    v_request_digest := pg_catalog.sha256(
        convert_to(
            jsonb_build_object(
                'amount', bursar.digest_numeric_text(p_amount),
                'original_entry_id', p_original_entry_id,
                'reason', p_reason,
                'metadata', COALESCE(p_metadata, '{}'::jsonb)
            )::text,
            'UTF8'
        )
    );

    SELECT *
    INTO v_existing
    FROM bursar.credit_ledger_entries
    WHERE account_id = v_original.account_id
      AND idempotency_key = p_idempotency_key;

    -- Resolve replay from the original caller request before recalculating an
    -- omitted amount. Reason and metadata are part of the idempotency contract
    -- even though they do not change arithmetic.
    IF FOUND THEN
        IF v_existing.kind <> 'refund'
           OR v_existing.reference_entry_id IS DISTINCT FROM p_original_entry_id
           OR v_existing.request_digest <> v_request_digest THEN
            RETURN QUERY
            SELECT
                NULL::uuid,
                v_subject_id,
                NULL::numeric,
                NULL::numeric,
                false,
                'idempotency_conflict'::text;
            RETURN;
        END IF;
        -- Expiry debits in the original transaction are part of the receipt.
        RETURN QUERY
        SELECT v_existing.id, v_subject_id, v_existing.amount::numeric,
            v_existing.balance_after + COALESCE(sum(expiry.amount), 0), true, NULL::text
        FROM bursar.credit_ledger_entries AS expiry
        WHERE expiry.reference_entry_id = v_existing.id AND expiry.kind = 'expiry';
        RETURN;
    END IF;

    SELECT COALESCE(sum(refund.amount), 0)
    INTO v_refunded
    FROM bursar.credit_ledger_entries AS refund
    WHERE refund.reference_entry_id = p_original_entry_id AND refund.kind = 'refund';

    v_refund_amount := COALESCE(p_amount, -v_original.amount - v_refunded);
    IF v_refund_amount <= 0 THEN
        RETURN QUERY SELECT NULL::uuid, v_subject_id, 0::numeric, v_balance, false, 'nothing_to_refund';
        RETURN;
    END IF;
    IF v_refunded + v_refund_amount > -v_original.amount THEN
        RETURN QUERY SELECT NULL::uuid, v_subject_id, v_refund_amount, NULL::numeric, false, 'refund_exceeds_original';
        RETURN;
    END IF;
    IF NOT bursar.is_credit_numeric(v_balance + v_refund_amount) THEN
        RETURN QUERY SELECT NULL::uuid, v_subject_id, v_refund_amount, v_balance, false, 'balance_out_of_range';
        RETURN;
    END IF;

    PERFORM set_config('bursar.mutation_context', 'internal', true);

    INSERT INTO bursar.credit_ledger_entries(
        account_id,
        kind,
        amount,
        balance_after,
        reference_entry_id,
        catalog_revision_id,
        idempotency_key,
        request_digest,
        operation,
        metadata
    )
    VALUES (
        v_account,
        'refund',
        v_refund_amount,
        v_balance + v_refund_amount,
        p_original_entry_id,
        v_original.catalog_revision_id,
        p_idempotency_key,
        v_request_digest,
        'refund',
        jsonb_strip_nulls(
            COALESCE(p_metadata, '{}'::jsonb)
            || jsonb_build_object('original_entry_id', p_original_entry_id, 'reason', p_reason)
        )
    )
    RETURNING id, credit_ledger_entries.balance_after
    INTO v_entry, v_balance;

    UPDATE bursar.credit_accounts
    SET balance = v_balance,
        version = version + 1
    WHERE id = v_account;

    v_remaining := v_refund_amount;

    FOR allocation_row IN
        SELECT
            allocation.id,
            allocation.lot_id,
            allocation.amount,
            lot.expires_at
        FROM bursar.credit_lot_allocations AS allocation
        JOIN bursar.credit_lots AS lot
          ON lot.id = allocation.lot_id
        WHERE allocation.debit_entry_id = p_original_entry_id
        ORDER BY allocation.id DESC
        FOR UPDATE OF lot
    LOOP
        SELECT COALESCE(sum(restored.amount), 0)
        INTO v_restored
        FROM bursar.credit_lot_restorations AS restored
        WHERE original_allocation_id = allocation_row.id;

        v_take := LEAST(
            v_remaining,
            allocation_row.amount - v_restored
        );

        IF v_take <= 0 THEN
            CONTINUE;
        END IF;

        UPDATE bursar.credit_lots
        SET consumed = consumed - v_take
        WHERE id = allocation_row.lot_id
          AND consumed >= v_take;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'lot restoration state mismatch'
                USING ERRCODE = '23514';
        END IF;

        INSERT INTO bursar.credit_lot_restorations(
            refund_entry_id,
            original_allocation_id,
            lot_id,
            amount
        )
        VALUES (
            v_entry,
            allocation_row.id,
            allocation_row.lot_id,
            v_take
        )
        RETURNING id INTO v_lot_restoration_id;

        v_restore_remaining := v_take;

        FOR source_allocation_row IN
            SELECT
                source_allocation.id,
                source_allocation.amount
            FROM bursar.credit_lot_source_allocations
                AS source_allocation
            WHERE source_allocation.lot_allocation_id = allocation_row.id
            ORDER BY source_allocation.id DESC
            FOR UPDATE
        LOOP
            SELECT COALESCE(sum(restored.amount), 0)
            INTO v_source_restored
            FROM bursar.credit_lot_source_restorations AS restored
            WHERE source_allocation_id = source_allocation_row.id;

            v_source_restore := LEAST(
                v_restore_remaining,
                source_allocation_row.amount - v_source_restored
            );

            IF v_source_restore <= 0 THEN
                CONTINUE;
            END IF;

            INSERT INTO bursar.credit_lot_source_restorations(
                lot_restoration_id,
                source_allocation_id,
                amount
            )
            VALUES (
                v_lot_restoration_id,
                source_allocation_row.id,
                v_source_restore
            );

            v_restore_remaining :=
                v_restore_remaining - v_source_restore;
            EXIT WHEN v_restore_remaining <= 0;
        END LOOP;

        IF v_restore_remaining > 0 THEN
            RAISE EXCEPTION 'lot source restoration state mismatch'
                USING ERRCODE = '23514';
        END IF;

        -- One allocation per debit and lot. Re-expire only the restored
        -- portion while the lot is locked, keeping the refund reference.
        IF allocation_row.expires_at <= now() THEN
            PERFORM bursar.targeted_lot_debit(
                allocation_row.lot_id, 'expiry', v_take,
                concat_ws(':', 'refund-expiry', v_entry, allocation_row.lot_id),
                v_entry
            );
        END IF;

        v_remaining := v_remaining - v_take;
        EXIT WHEN v_remaining <= 0;
    END LOOP;

    -- The unallocated part of the original debit was credit-line debt. A
    -- refund first repays any current debt; if that debt has since been paid,
    -- the excess becomes a normal default-bucket lot.
    v_remaining := GREATEST(v_remaining - GREATEST(v_refund_amount - v_balance, 0), 0);

    IF v_remaining > 0 THEN
        SELECT bucket.*
        INTO v_bucket
        FROM bursar.catalog_buckets AS bucket
        JOIN bursar.catalog_revisions AS revision
          ON revision.id = bucket.catalog_revision_id
         AND revision.status = 'active'
        WHERE bucket.is_default;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'active default bucket missing'
                USING ERRCODE = '23503';
        END IF;

        v_revision := v_bucket.catalog_revision_id;
        v_expiry := bursar.expiry_policy_at(
            v_subject_id,
            v_revision,
            v_bucket.expiry_policy,
            now(),
            NULL
        );

        INSERT INTO bursar.credit_lots(
            account_id,
            source_entry_id,
            catalog_revision_id,
            bucket_key,
            priority,
            granted,
            expires_at,
            expiry_policy_snapshot,
            source_type
        )
        VALUES (
            v_account,
            v_entry,
            v_revision,
            v_bucket.bucket_key,
            v_bucket.priority,
            v_remaining,
            v_expiry,
            v_bucket.expiry_policy,
            'refund'
        )
        RETURNING id INTO v_new_lot;

        INSERT INTO bursar.credit_lot_sources(
            lot_id,ledger_entry_id,amount,source_type
        )
        VALUES(v_new_lot,v_entry,v_remaining,'refund');
    END IF;

    -- Quota usage measures the work represented by a usage charge, not
    -- its monetary value. Reverse that usage only once the charge has
    -- been refunded in full; a partial credit refund must not erase an
    -- entire invocation from quota accounting.
    IF v_refunded + v_refund_amount = -v_original.amount THEN
        FOR v_quota_event IN
            SELECT
                event.*,
                event.amount + COALESCE(sum(correction.amount), 0) AS remaining_amount
            FROM bursar.quota_usage_events AS event
            JOIN bursar.credit_usage_charges AS charge
              ON charge.id = event.usage_charge_id
            LEFT JOIN bursar.quota_usage_events AS correction
              ON correction.correction_of_event_id = event.id
            WHERE charge.ledger_entry_id = p_original_entry_id
              AND event.correction_of_event_id IS NULL
            GROUP BY event.tenant_id, event.id
            HAVING event.amount + COALESCE(sum(correction.amount), 0) > 0
        LOOP
            v_correction_event_id := NULL;

            INSERT INTO bursar.quota_usage_events(
                account_id,
                plan_id,
                catalog_revision_id,
                catalog_quota_id,
                quota_key,
                operation_key,
                measure_key,
                amount,
                event_at,
                usage_charge_id,
                correction_of_event_id,
                idempotency_key,
                request_digest,
                metadata
            )
            VALUES(
                v_quota_event.account_id,
                v_quota_event.plan_id,
                v_quota_event.catalog_revision_id,
                v_quota_event.catalog_quota_id,
                v_quota_event.quota_key,
                v_quota_event.operation_key,
                v_quota_event.measure_key,
                -v_quota_event.remaining_amount,
                v_quota_event.event_at,
                v_quota_event.usage_charge_id,
                v_quota_event.id,
                concat_ws(
                    ':',
                    'refund-quota',
                    v_entry,
                    v_quota_event.id
                ),
                pg_catalog.sha256(
                    convert_to(
                        jsonb_build_object(
                            'refund_entry_id', v_entry,
                            'quota_event_id', v_quota_event.id,
                            'amount', bursar.digest_numeric_text(
                                -v_quota_event.remaining_amount
                            )
                        )::text,
                        'UTF8'
                    )
                ),
                jsonb_strip_nulls(
                    COALESCE(p_metadata, '{}'::jsonb)
                    || jsonb_build_object(
                        'original_entry_id', p_original_entry_id,
                        'refund_entry_id', v_entry,
                        'reason', p_reason
                    )
                )
            )
            ON CONFLICT (
                account_id,
                catalog_quota_id,
                idempotency_key
            ) DO NOTHING
            RETURNING id INTO v_correction_event_id;

            -- Non-rolling quotas use quota_windows as their admission cache.
            -- Rolling quotas read the immutable event stream directly.
            IF v_correction_event_id IS NOT NULL THEN
                UPDATE bursar.quota_windows
                SET consumed = greatest(
                    0,
                    consumed - v_quota_event.remaining_amount
                )
                WHERE account_id = v_quota_event.account_id
                  AND plan_id = v_quota_event.plan_id
                  AND catalog_revision_id = v_quota_event.catalog_revision_id
                  AND quota_key = v_quota_event.quota_key
                  AND v_quota_event.event_at >= window_start
                  AND v_quota_event.event_at < window_end;
            END IF;
        END LOOP;
    END IF;

    SELECT account.balance INTO v_balance
    FROM bursar.credit_accounts AS account
    WHERE account.id = v_account;

    RETURN QUERY SELECT v_entry, v_subject_id, v_refund_amount, v_balance, false, NULL::text;
END
$$;

-- 4. Operation-scoped revocation

-- Lock the tenant account and revoke every remaining lot sourced by one operation
-- in deterministic allocation order. The account lock serializes repeated calls,
-- and each aggregate result reports only credits revoked by that call. Any child
-- failure rolls back the whole aggregate.
CREATE FUNCTION bursar.revoke_subject_credits_by_operation(
    p_subject_id uuid,
    p_operation text
)
RETURNS TABLE (
    revoked numeric,
    balance_after numeric,
    error_code text
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_account uuid;
    v_revoked numeric := 0;
    v_invocation_id uuid := gen_random_uuid();
    lot_row record;
BEGIN
    IF p_subject_id IS NULL
       OR NOT bursar.is_nonempty_bounded_text(p_operation, 255)
    THEN
        RETURN QUERY
        SELECT 0::numeric, NULL::numeric, 'invalid_request';
        RETURN;
    END IF;

    v_account := bursar.account_for_subject(p_subject_id);

    FOR lot_row IN
        SELECT
            lot.id,
            lot.granted - lot.consumed AS amount
        FROM bursar.credit_lots AS lot
        JOIN bursar.credit_ledger_entries AS source_entry
          ON source_entry.id = lot.source_entry_id
        WHERE lot.account_id = v_account
          AND lot.consumed < lot.granted
          AND source_entry.operation = p_operation
        ORDER BY
            lot.priority,
            lot.expires_at NULLS LAST,
            lot.created_at,
            lot.id
        FOR UPDATE OF lot
    LOOP
        -- Propagate errors so a failed debit rolls back every earlier lot.
        PERFORM bursar.targeted_lot_debit(
            lot_row.id, 'revocation', lot_row.amount,
            concat_ws(':', 'operation-revocation', v_invocation_id, lot_row.id)
        );

        v_revoked := v_revoked + lot_row.amount;
    END LOOP;

    RETURN QUERY
    SELECT
        v_revoked,
        account.balance::numeric,
        NULL::text
    FROM bursar.credit_accounts AS account
    WHERE account.id = v_account;
END
$$;

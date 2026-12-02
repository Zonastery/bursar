-- Migration: 009_credit_account_rpc.sql
-- Purpose: Provision tenant accounts, execute grant programs, and post ledger credit.
-- Depends on: Foundational schema through 007_indexes.sql and 008_catalog_rpc.sql.
-- Security: SECURITY DEFINER RPCs use an empty search path, tenant-scoped RLS,
--   and account-first locks; the trigger resolver is restricted to trusted roles.

-- Provision credit accounts, execute grants, and post ledger credit.

-- Idempotently create or lock the tenant-scoped subject account. Financial
-- operations may need an account before the host sends its signup event.

CREATE FUNCTION bursar.account_for_subject(
    p_subject_id uuid,
    p_kind text DEFAULT 'personal'
)
RETURNS uuid
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_id uuid;
    v_pseudonymized_at timestamptz;
BEGIN
    IF p_subject_id IS NULL
       OR p_kind IS NULL
       OR p_kind NOT IN ('personal', 'team')
    THEN
        RAISE EXCEPTION 'invalid account subject or kind'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO bursar.subjects(id)
    VALUES (p_subject_id)
    ON CONFLICT (tenant_id, id) DO NOTHING;

    -- Serialize provisioning with pseudonymization. A plain visibility check can
    -- race after it returns and create a fresh financial account for an erased
    -- subject before the other transaction commits.
    SELECT subject.pseudonymized_at
    INTO v_pseudonymized_at
    FROM bursar.subjects AS subject
    WHERE subject.id = p_subject_id
    FOR UPDATE;

    IF v_pseudonymized_at IS NOT NULL THEN
        RAISE EXCEPTION 'subject is pseudonymized'
            USING ERRCODE = '55000';
    END IF;

    INSERT INTO bursar.credit_accounts(subject_id, account_kind)
    VALUES (p_subject_id, p_kind)
    ON CONFLICT (tenant_id, subject_id, account_kind) DO NOTHING
    RETURNING id INTO v_id;

    IF NOT FOUND THEN
        SELECT id
        INTO v_id
        FROM bursar.credit_accounts
        WHERE subject_id = p_subject_id
          AND account_kind = p_kind
        FOR UPDATE;
    END IF;

    RETURN v_id;
END
$$;

-- Execute one active tenant catalog grant program with subject- or event-scoped
-- idempotency, deterministic recipient selection, and exact numeric awards posted
-- through post_credit. SECURITY DEFINER trusts the bound tenant and returns stable
-- replay rows or explicit domain error codes without partially applying awards.
CREATE FUNCTION bursar.execute_grant_program(
    p_trigger_type text,
    p_program_key text,
    p_subject_id uuid,
    p_event_key text,
    p_referrer_subject_id uuid DEFAULT NULL,
    p_region text DEFAULT NULL,
    p_metadata jsonb DEFAULT '{}'::jsonb
)
RETURNS TABLE (
    grant_event_id uuid,
    grant_award_id uuid,
    recipient_subject_id uuid,
    ledger_entry_id uuid,
    amount numeric,
    replayed boolean,
    error_code text
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_revision uuid;
    v_program bursar.catalog_grant_programs;
    v_event bursar.grant_program_events;
    v_award record;
    v_post record;
    v_account uuid;
    v_recipient uuid;
    v_plan_key text;
    v_award_count integer;
    v_expiry_policy jsonb;
    v_expires_at timestamptz;
    v_region text;
    v_event_metadata jsonb;
    v_lock_subject uuid;
BEGIN
    -- Canonicalize short ISO-like region codes once. The raw-size guard keeps
    -- pathological inputs out of upper()/btrim() while still accepting modest
    -- surrounding whitespace from HTTP clients.
    v_region := CASE
        WHEN p_region IS NULL OR octet_length(p_region) > 16 THEN NULL
        ELSE upper(btrim(p_region))
    END;

    IF p_subject_id IS NULL
       OR p_trigger_type IS NULL
       OR p_trigger_type NOT IN (
           'account_created',
           'referral_completed',
           'promo_code_redeemed',
           'manual'
       )
       OR NOT bursar.is_nonempty_text(p_program_key)
       OR NOT bursar.is_nonempty_text(p_event_key)
       OR NOT bursar.is_bounded_json_object(
           COALESCE(p_metadata, '{}'::jsonb),
           16384
       )
       OR (
           p_region IS NOT NULL
           AND (
               octet_length(p_region) > 16
               OR v_region !~ '^[A-Z]{2}(-[A-Z0-9]{1,3})?$'
           )
       )
       OR (
           p_trigger_type = 'referral_completed'
           AND (
               p_referrer_subject_id IS NULL
               OR p_referrer_subject_id = p_subject_id
           )
       )
    THEN
        RETURN QUERY
        SELECT
            NULL::uuid,
            NULL::uuid,
            NULL::uuid,
            NULL::uuid,
            NULL::numeric,
            false,
            'invalid_request';
        RETURN;
    END IF;

    v_event_metadata := COALESCE(p_metadata, '{}'::jsonb)
        || jsonb_build_object('region', v_region);
    IF NOT bursar.is_bounded_json_object(v_event_metadata, 16384) THEN
        RETURN QUERY
        SELECT
            NULL::uuid,
            NULL::uuid,
            NULL::uuid,
            NULL::uuid,
            NULL::numeric,
            false,
            'invalid_request';
        RETURN;
    END IF;

    -- Replay against the original event contract before consulting current policy.
    -- Lock both possible recipients in stable order, including first requests.
    FOR v_lock_subject IN
        SELECT DISTINCT input.subject_id
        FROM unnest(ARRAY[p_subject_id, p_referrer_subject_id]) AS input(subject_id)
        WHERE input.subject_id IS NOT NULL
        ORDER BY input.subject_id
    LOOP
        PERFORM pg_advisory_xact_lock(hashtextextended(
            'bursar.tenant:' || bursar.require_tenant_id()::text
            || ':grant-subject:' || v_lock_subject::text, 0));
    END LOOP;

    -- Exact event identity survives removal, eligibility changes and scope changes.
    SELECT event.* INTO v_event
    FROM bursar.grant_program_events AS event
    WHERE event.program_key = p_program_key
      AND event.subject_id = p_subject_id
      AND event.event_key = p_event_key;

    SELECT id INTO v_revision
    FROM bursar.catalog_revisions WHERE status = 'active';
    IF v_revision IS NOT NULL THEN
        SELECT program.* INTO v_program
        FROM bursar.catalog_grant_programs AS program
        WHERE program.catalog_revision_id = v_revision
          AND program.program_key = p_program_key
          AND program.trigger_type = p_trigger_type;
    END IF;

    -- For a genuinely new event, the *current* subject scope means one award
    -- per subject, including awards originally posted under event scope.
    IF v_event.id IS NULL AND v_program.id IS NOT NULL
       AND v_program.idempotency_scope = 'subject'
    THEN
        SELECT event.* INTO v_event
        FROM bursar.grant_program_events AS event
        WHERE event.program_key = p_program_key
          AND event.subject_id = p_subject_id
        ORDER BY event.created_at, event.id
        LIMIT 1;
    END IF;

    IF v_event.id IS NOT NULL THEN
        IF NOT EXISTS (
            SELECT 1 FROM bursar.catalog_grant_programs AS original
            WHERE original.id = v_event.grant_program_id
              AND original.trigger_type = p_trigger_type
        ) OR v_event.referrer_subject_id IS DISTINCT FROM p_referrer_subject_id
          OR v_event.metadata IS DISTINCT FROM v_event_metadata
        THEN
            RETURN QUERY SELECT NULL::uuid, NULL::uuid, NULL::uuid,
                NULL::uuid, NULL::numeric, false, 'idempotency_conflict';
            RETURN;
        END IF;
        RETURN QUERY
        SELECT v_event.id, execution.catalog_grant_award_id,
            execution.recipient_subject_id, execution.ledger_entry_id,
            entry.amount::numeric, true, NULL::text
        FROM bursar.grant_award_executions AS execution
        JOIN bursar.catalog_grant_awards AS award ON award.id = execution.catalog_grant_award_id
        JOIN bursar.credit_ledger_entries AS entry ON entry.id = execution.ledger_entry_id
        WHERE execution.grant_event_id = v_event.id
        ORDER BY award.award_index;
        RETURN;
    END IF;

    IF v_revision IS NULL THEN
        RETURN QUERY SELECT NULL::uuid, NULL::uuid, NULL::uuid,
            NULL::uuid, NULL::numeric, false, 'missing_active_catalog';
        RETURN;
    END IF;
    IF v_program.id IS NULL THEN
        RETURN QUERY SELECT NULL::uuid, NULL::uuid, NULL::uuid,
            NULL::uuid, NULL::numeric, false, 'unknown_grant_program';
        RETURN;
    END IF;

    IF (
        v_program.availability->>'starts_at' IS NOT NULL
        AND (v_program.availability->>'starts_at')::timestamptz > now()
    ) OR (
        v_program.availability->>'ends_at' IS NOT NULL
        AND (v_program.availability->>'ends_at')::timestamptz <= now()
    ) OR (
        jsonb_array_length(
            COALESCE(v_program.availability->'regions', '[]'::jsonb)
        ) > 0
        AND (
            v_region IS NULL
            OR NOT (
                v_program.availability->'regions' ? v_region
            )
        )
    )
    THEN
        RETURN QUERY
        SELECT
            NULL::uuid,
            NULL::uuid,
            NULL::uuid,
            NULL::uuid,
            NULL::numeric,
            false,
            'grant_unavailable';
        RETURN;
    END IF;

    INSERT INTO bursar.subjects(id)
    VALUES (p_subject_id)
    ON CONFLICT (tenant_id, id) DO NOTHING;

    -- account_for_subject retains the account lock through this transaction.
    v_account := bursar.account_for_subject(p_subject_id);

    SELECT assignment.plan_key
    INTO v_plan_key
    FROM bursar.account_plan_assignments AS assignment
    WHERE assignment.account_id = v_account
      AND assignment.starts_at <= now()
      AND (
          assignment.ends_at IS NULL
          OR assignment.ends_at > now()
      );

    IF (
        jsonb_array_length(
            COALESCE(v_program.eligibility->'plans', '[]'::jsonb)
        ) > 0
        AND (
            v_plan_key IS NULL
            OR NOT (v_program.eligibility->'plans' ? v_plan_key)
        )
    ) OR (
        jsonb_array_length(
            COALESCE(v_program.eligibility->'regions', '[]'::jsonb)
        ) > 0
        AND (
            v_region IS NULL
            OR NOT (
                v_program.eligibility->'regions' ? v_region
            )
        )
    )
    THEN
        RETURN QUERY
        SELECT
            NULL::uuid,
            NULL::uuid,
            NULL::uuid,
            NULL::uuid,
            NULL::numeric,
            false,
            'grant_ineligible';
        RETURN;
    END IF;

    SELECT count(*)::integer
    INTO v_award_count
    FROM bursar.grant_program_events AS event
    WHERE event.program_key = v_program.program_key
      AND event.subject_id = p_subject_id;

    IF v_award_count >= v_program.max_awards_per_subject THEN
        RETURN QUERY
        SELECT
            NULL::uuid,
            NULL::uuid,
            NULL::uuid,
            NULL::uuid,
            NULL::numeric,
            false,
            'grant_award_limit_reached';
        RETURN;
    END IF;

    -- Defer referrer provisioning until after an event-scope retry has been
    -- proven to match. A conflicting retry must not create unrelated state.
    IF p_referrer_subject_id IS NOT NULL THEN
        INSERT INTO bursar.subjects(id)
        VALUES (p_referrer_subject_id)
        ON CONFLICT (tenant_id, id) DO NOTHING;
    END IF;

    INSERT INTO bursar.grant_program_events(
        catalog_revision_id,
        grant_program_id,
        program_key,
        subject_id,
        event_key,
        idempotency_scope,
        referrer_subject_id,
        metadata
    )
    VALUES (
        v_revision,
        v_program.id,
        v_program.program_key,
        p_subject_id,
        p_event_key,
        v_program.idempotency_scope,
        p_referrer_subject_id,
        v_event_metadata
    )
    RETURNING * INTO v_event;

    FOR v_award IN
        SELECT award.*
        FROM bursar.catalog_grant_awards AS award
        WHERE award.grant_program_id = v_program.id
        ORDER BY award.award_index
    LOOP
        v_recipient := CASE v_award.recipient
            WHEN 'referrer' THEN p_referrer_subject_id
            ELSE p_subject_id
        END;

        IF v_recipient IS NULL THEN
            RAISE EXCEPTION
                'grant award requires a referrer recipient'
                USING ERRCODE = '22023';
        END IF;

        SELECT COALESCE(
            v_award.expiry_policy,
            bucket.expiry_policy
        )
        INTO v_expiry_policy
        FROM bursar.catalog_buckets AS bucket
        WHERE bucket.catalog_revision_id = v_revision
          AND bucket.bucket_key = v_award.bucket_key;

        v_expires_at := bursar.expiry_policy_at(
            v_recipient,
            v_revision,
            v_expiry_policy,
            now(),
            NULL
        );

        SELECT *
        INTO v_post
        FROM bursar.post_credit(
            v_recipient,
            'grant',
            v_award.amount::numeric,
            -- Catalog keys may consume their full 255-character budget. Use
            -- a stable digest so the derived ledger operation stays bounded
            -- without conflating long keys that share a prefix.
            'grant_program:' || encode(
                extensions.digest(
                    convert_to(v_program.program_key, 'UTF8'),
                    'sha256'
                ),
                'hex'
            ),
            concat_ws(
                ':',
                'grant-award',
                v_event.id,
                v_award.id,
                v_recipient
            ),
            v_event_metadata
                || jsonb_build_object(
                    'grant_event_id', v_event.id,
                    'grant_program_id', v_program.id,
                    'grant_award_id', v_award.id,
                    'trigger', p_trigger_type
                ),
            v_award.bucket_key,
            v_revision,
            v_expires_at,
            NULL
        );

        IF v_post.error_code IS NOT NULL THEN
            RAISE EXCEPTION 'grant program posting failed: %',
                v_post.error_code
                USING ERRCODE = '23514';
        END IF;

        INSERT INTO bursar.grant_award_executions(
            grant_event_id,
            catalog_grant_award_id,
            catalog_revision_id,
            recipient_subject_id,
            ledger_entry_id
        )
        VALUES (
            v_event.id,
            v_award.id,
            v_revision,
            v_recipient,
            v_post.entry_id
        );

        RETURN QUERY
        SELECT
            v_event.id,
            v_award.id,
            v_recipient,
            v_post.entry_id,
            v_award.amount::numeric,
            false,
            NULL::text;
    END LOOP;
END
$$;

-- 2. Host signup trigger boundary

-- Both the SDK and host-table trigger use this transaction. The shared catalog
-- lock allows concurrent signups while holding the selected revision stable.
CREATE FUNCTION bursar.provision_subject_account(
    p_subject_id uuid,
    p_event_key text,
    p_region text DEFAULT NULL,
    p_metadata jsonb DEFAULT '{}'::jsonb
)
RETURNS TABLE (plan_key text, plan_assigned boolean, grants jsonb, error_code text)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_tenant uuid := bursar.require_tenant_id();
    v_revision uuid;
    v_default_plan uuid;
    v_default_key text;
    v_account uuid;
    v_receipt jsonb;
    v_digest text;
    v_pseudonymized_at timestamptz;
BEGIN
    IF p_subject_id IS NULL OR NOT bursar.is_nonempty_text(p_event_key)
       OR NOT bursar.is_bounded_json_object(COALESCE(p_metadata, '{}'::jsonb), 16384)
       OR (p_region IS NOT NULL AND (octet_length(p_region) > 16
           OR upper(btrim(p_region)) !~ '^[A-Z]{2}(-[A-Z0-9]{1,3})?$')) THEN
        RAISE EXCEPTION 'invalid signup request' USING ERRCODE = '22023';
    END IF;
    v_digest := encode(extensions.digest(convert_to(jsonb_build_object(
        'region', CASE WHEN p_region IS NULL THEN NULL ELSE upper(btrim(p_region)) END,
        'metadata', COALESCE(p_metadata, '{}'::jsonb)
    )::text, 'UTF8'), 'sha256'), 'hex');
    PERFORM pg_advisory_xact_lock_shared(hashtextextended(
        'bursar.tenant:' || v_tenant::text || ':catalog.active', 0));
    -- Match grant execution's advisory -> subject -> account lock order. Locking
    -- an existing subject does not create one when the catalog is unavailable.
    PERFORM pg_advisory_xact_lock(hashtextextended(
        'bursar.tenant:' || v_tenant::text || ':grant-subject:' || p_subject_id::text, 0));
    SELECT subject.pseudonymized_at INTO v_pseudonymized_at
    FROM bursar.subjects AS subject WHERE subject.id = p_subject_id FOR UPDATE;
    IF v_pseudonymized_at IS NOT NULL THEN
        RAISE EXCEPTION 'subject is pseudonymized' USING ERRCODE = '55000';
    END IF;
    SELECT account.id, account.signup_receipt INTO v_account, v_receipt
    FROM bursar.credit_accounts AS account
    WHERE account.subject_id = p_subject_id AND account.account_kind = 'personal'
    FOR UPDATE;
    IF v_receipt IS NOT NULL THEN
        SELECT assignment.plan_key INTO plan_key FROM bursar.account_plan_assignments AS assignment
        WHERE assignment.account_id = v_account;
        plan_key := COALESCE(plan_key, v_receipt->>'plan_key');
        plan_assigned := false;
        IF v_receipt->>'request_digest' IS DISTINCT FROM v_digest THEN
            grants := jsonb_build_array(jsonb_build_object(
                'grant_event_id', NULL, 'grant_award_id', NULL, 'recipient_subject_id', NULL,
                'ledger_entry_id', NULL, 'amount', NULL, 'replayed', false,
                'error_code', 'idempotency_conflict'
            ));
        ELSE
            SELECT COALESCE(jsonb_agg(
                CASE WHEN item.value->>'error_code' IS NULL
                    THEN item.value || jsonb_build_object('replayed', true)
                    ELSE item.value END ORDER BY item.ordinality
            ), '[]'::jsonb) INTO grants
            FROM jsonb_array_elements(v_receipt->'grants') WITH ORDINALITY AS item(value, ordinality);
        END IF;
        RETURN NEXT;
        RETURN;
    END IF;

    SELECT revision.id, plan.id, plan.plan_key INTO v_revision, v_default_plan, v_default_key
    FROM bursar.catalog_revisions AS revision
    LEFT JOIN bursar.catalog_plans AS plan ON plan.catalog_revision_id = revision.id
      AND plan.plan_key = revision.source_document #>> '{catalog,default_plan}'
    WHERE revision.status = 'active';
    IF v_default_plan IS NULL THEN
        RETURN QUERY SELECT NULL::text, false, '[]'::jsonb,
            CASE WHEN v_revision IS NULL THEN 'missing_active_catalog' ELSE 'missing_default_plan' END;
        RETURN;
    END IF;

    v_account := bursar.account_for_subject(p_subject_id);
    SELECT assignment.plan_key INTO plan_key FROM bursar.account_plan_assignments AS assignment
    WHERE assignment.account_id = v_account FOR UPDATE;
    plan_assigned := NOT FOUND;
    IF plan_assigned THEN
        IF NOT bursar.assign_plan(p_subject_id, v_default_plan) THEN
            RAISE EXCEPTION 'Bursar account provisioning failed' USING ERRCODE = '55000';
        END IF;
        plan_key := v_default_key;
    END IF;

    SELECT COALESCE(jsonb_agg(
        (to_jsonb(award) - 'ordinality') || jsonb_build_object('amount', award.amount::text)
        ORDER BY program.program_key, award.ordinality
    ), '[]'::jsonb) INTO grants
    FROM bursar.catalog_grant_programs AS program
    CROSS JOIN LATERAL bursar.execute_grant_program(
        'account_created', program.program_key, p_subject_id, p_event_key, NULL, p_region, p_metadata
    ) WITH ORDINALITY AS award
    WHERE program.catalog_revision_id = v_revision AND program.trigger_type = 'account_created';
    UPDATE bursar.credit_accounts SET signup_receipt = jsonb_build_object(
        'request_digest', v_digest, 'plan_key', plan_key, 'grants', grants
    ) WHERE id = v_account;
    RETURN NEXT;
END
$$;

-- Resolve the host-configured tenant before the runtime trigger binds RLS
-- context. This narrowly scoped helper retains the migration owner in the
-- multitenancy security step; migration 029 allow-lists runtime and operator use.
CREATE FUNCTION bursar.resolve_active_tenant_for_trigger(
    p_tenant_slug text
)
RETURNS uuid
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_tenant_id uuid;
BEGIN
    IF p_tenant_slug IS NULL
       OR length(btrim(p_tenant_slug)) NOT BETWEEN 1 AND 100
       OR lower(btrim(p_tenant_slug))
          !~ '^[a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?$'
    THEN
        RAISE EXCEPTION 'invalid Bursar tenant slug'
            USING ERRCODE = '22023';
    END IF;

    SELECT id
    INTO v_tenant_id
    FROM bursar.tenants
    WHERE slug = lower(btrim(p_tenant_slug))
      AND status = 'active';

    IF v_tenant_id IS NULL THEN
        RAISE EXCEPTION 'Bursar tenant is not provisioned or active'
            USING ERRCODE = '55000';
    END IF;

    RETURN v_tenant_id;
END
$$;

COMMENT ON FUNCTION bursar.resolve_active_tenant_for_trigger(text) IS
'Internal resolver used by the host-table trigger before tenant RLS context is bound.';

-- Host applications attach this hook to their own principal table and pass
-- their provisioned tenant slug as the sole trigger argument. Bursar owns
-- tenant lookup, context binding, default-plan assignment, and signup grants.
CREATE FUNCTION bursar.provision_subject_account_on_insert()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_tenant_id uuid;
    v_error text;
BEGIN
    IF TG_NARGS <> 1 THEN
        RAISE EXCEPTION
            'Bursar signup trigger requires exactly one tenant slug'
            USING ERRCODE = '22023';
    END IF;

    v_tenant_id :=
        bursar.resolve_active_tenant_for_trigger(TG_ARGV[0]);

    PERFORM set_config(
        'bursar.tenant_id',
        v_tenant_id::text,
        true
    );

    PERFORM set_config('bursar.provider_environment',
        (SELECT provider_environment FROM bursar.tenants WHERE id = v_tenant_id), true);
    PERFORM bursar.require_tenant_id();

    SELECT signup.error_code INTO v_error
    FROM bursar.provision_subject_account(NEW.id, NEW.id::text) AS signup;
    IF v_error IS NOT NULL THEN
        RAISE EXCEPTION 'Bursar signup failed: %', v_error USING ERRCODE = '55000';
    END IF;

    RETURN NEW;
END
$$;

COMMENT ON FUNCTION bursar.provision_subject_account_on_insert() IS
'Tenant-aware signup hook that assigns the active default plan and runs account_created grants.';

-- 3. Ordered credit availability

-- Return unreserved, unexpired lot credit that sorts before a configured
-- allowance priority. Account-scoped mutation RPCs hold the credit-account row
-- lock before calling this helper, so the balance and aggregate lease holds are
-- one atomic ordering snapshot.
CREATE FUNCTION bursar.available_credit_before_priority(
    p_account_id uuid,
    p_priority integer,
    p_excluded_lease_id uuid DEFAULT NULL
)
RETURNS numeric
LANGUAGE sql
STABLE
SECURITY INVOKER
SET search_path TO ''
AS $$
    WITH available AS (
        SELECT COALESCE(sum(lot.granted - lot.consumed), 0) AS amount
        FROM bursar.credit_lots AS lot
        WHERE lot.account_id = p_account_id
          AND lot.consumed < lot.granted
          AND (lot.expires_at IS NULL OR lot.expires_at > now())
          AND p_priority IS NOT NULL
          AND lot.priority < p_priority
    ),
    holds AS (
        SELECT COALESCE(
            sum(lease.reserved_amount - lease.reserved_allowance),
            0
        ) AS amount
        FROM bursar.credit_leases AS lease
        WHERE lease.account_id = p_account_id
          AND lease.status = 'active'
          AND lease.expires_at > now()
          AND (
              p_excluded_lease_id IS NULL
              OR lease.id <> p_excluded_lease_id
          )
    )
    SELECT greatest(available.amount - holds.amount, 0)
    FROM available
    CROSS JOIN holds
$$;

-- 4. Exact ledger posting

-- Lock the tenant account before replay detection and all lot mutations, hash
-- canonical numeric text into the idempotency contract, and atomically append
-- the ledger entry, cached balance, lot/source allocations, and debt state.
-- Internal mutation context is transaction-local; stable retries return the
-- original entry while divergent payloads fail with idempotency_conflict.
CREATE FUNCTION bursar.post_credit(
    p_subject_id uuid,
    p_kind bursar.ledger_entry_kind,
    p_amount numeric,
    p_operation text,
    p_idempotency_key text,
    p_request jsonb DEFAULT '{}'::jsonb,
    p_bucket_key text DEFAULT 'default',
    p_catalog_revision_id uuid DEFAULT NULL,
    p_expires_at timestamptz DEFAULT NULL,
    p_minimum_balance numeric DEFAULT NULL
)
RETURNS TABLE (
    entry_id uuid,
    balance_after numeric,
    replayed boolean,
    error_code text,
    lifetime_purchased numeric,
    resolved_bucket_key text
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_account uuid;
    v_old bursar.credit_ledger_entries;
    v_entry uuid;
    v_balance numeric;
    v_lifetime_purchased numeric;
    v_digest bytea;
    v_available numeric;
    v_target_available numeric;
    v_reserved numeric := 0;
    v_remaining numeric;
    v_take numeric;
    v_lot record;
    v_revision uuid;
    v_effective_expiry timestamptz;
    v_bucket_key text;
    v_bucket bursar.catalog_buckets;
    v_policy_minimum numeric := 0;
    v_lot_amount numeric;
    v_debt_repayment numeric;
    v_lot_id uuid;
    v_source_type text;
    v_debit_bucket_key text;
    v_allocation_id uuid;
    v_source record;
    v_source_remaining numeric;
    v_source_take numeric;
    v_settling_minimum numeric;
    v_requested_minimum_balance numeric;
BEGIN
    -- PostgreSQL numeric column assignment rounds implicitly. Normalize before
    -- validation and hashing so every SDK observes one explicit 6dp contract.
    p_amount := round(p_amount, 6);
    p_minimum_balance := CASE
        WHEN p_minimum_balance IS NULL THEN NULL
        ELSE round(p_minimum_balance, 6)
    END;
    v_requested_minimum_balance := p_minimum_balance;

    IF p_subject_id IS NULL
       OR p_kind IS NULL
       OR p_amount IS NULL
       OR NOT bursar.is_credit_numeric(p_amount)
       OR p_amount = 0
       OR NOT bursar.is_nonempty_text(p_operation)
       OR NOT bursar.is_bounded_text(p_operation, 255)
       OR NOT bursar.is_nonempty_text(p_idempotency_key)
       OR NOT bursar.is_bounded_text(p_idempotency_key, 255)
       -- Bucket keys are canonical catalog identifiers. NULL retains the
       -- documented default/all-buckets behavior; non-NULL values must
       -- already be trimmed and fit the catalog key budget before hashing.
       OR (
           p_bucket_key IS NOT NULL
           AND NOT bursar.is_nonempty_bounded_text(p_bucket_key, 255)
       )
       OR (
           p_minimum_balance IS NOT NULL
           AND NOT bursar.is_credit_numeric(p_minimum_balance)
       )
       OR (
           p_expires_at IS NOT NULL
           AND NOT pg_catalog.isfinite(p_expires_at)
       )
       OR NOT bursar.is_bounded_json_object(
           COALESCE(p_request, '{}'::jsonb),
           16384
       )
       OR (
           p_amount > 0
           AND p_kind NOT IN (
               'grant', 'purchase', 'refund', 'release', 'adjustment'
           )
       )
       OR (
           p_amount < 0
           AND p_kind NOT IN (
               'usage',
               'expiry',
               'revocation',
               'refund_clawback',
               'reservation',
               'adjustment'
           )
       )
    THEN
        RETURN QUERY
        SELECT NULL::uuid, NULL::numeric, false, 'invalid_request', NULL::numeric, NULL::text;
        RETURN;
    END IF;

    v_account := bursar.account_for_subject(p_subject_id);

    -- This lock serializes both the balance snapshot and the idempotency check.
    -- Checking idempotency before this lock allows two first attempts to race
    -- into the unique index.
    SELECT balance, account.lifetime_purchased::numeric
    INTO v_balance, v_lifetime_purchased
    FROM bursar.credit_accounts AS account
    WHERE account.id = v_account
    FOR UPDATE;

    -- Idempotency is a property of caller input, not of the plan policy that
    -- happens to be active when a retry arrives. Check it before expiry or
    -- policy work so an exact retry has no new accounting side effects.
    v_digest := extensions.digest(
        convert_to(
            jsonb_build_object(
                'amount', bursar.digest_numeric_text(p_amount),
                'kind', p_kind::text,
                'operation', p_operation,
                'bucket', p_bucket_key,
                'catalog_revision_id', p_catalog_revision_id,
                'expires_at', p_expires_at,
                'minimum_balance',
                    bursar.digest_numeric_text(v_requested_minimum_balance),
                'request', COALESCE(p_request, '{}'::jsonb)
            )::text,
            'UTF8'
        ),
        'sha256'
    );

    SELECT *
    INTO v_old
    FROM bursar.credit_ledger_entries
    WHERE account_id = v_account
      AND idempotency_key = p_idempotency_key;

    IF FOUND THEN
        IF v_old.request_digest <> v_digest THEN
            RETURN QUERY
            SELECT NULL::uuid, NULL::numeric, false, 'idempotency_conflict', NULL::numeric, NULL::text;
        ELSE
            RETURN QUERY
            SELECT v_old.id, v_old.balance_after::numeric, true, NULL::text,
                   v_old.lifetime_purchased_after::numeric, v_old.resolved_bucket_key;
        END IF;
        RETURN;
    END IF;

    IF p_kind = 'purchase' THEN
        v_lifetime_purchased := v_lifetime_purchased + p_amount;
    END IF;

    -- Expiry is an accounting event, not merely a read filter. Settle this
    -- account's due lots before using its cached balance so a credit line
    -- cannot spend against expired credits and later make expiry impossible.
    FOR v_lot IN
        SELECT id, granted - consumed AS amount
        FROM bursar.credit_lots
        WHERE account_id = v_account
          AND expires_at <= now()
          AND consumed < granted
        ORDER BY expires_at, id
        FOR UPDATE
    LOOP
        PERFORM bursar.targeted_lot_debit(
            v_lot.id,
            'expiry',
            v_lot.amount,
            'expiry:' || v_lot.id::text
        );
    END LOOP;

    SELECT balance
    INTO v_balance
    FROM bursar.credit_accounts
    WHERE id = v_account;

    -- An in-flight lease is a durable admission decision. Settlement uses the
    -- minimum-balance policy captured at reservation time even if the subject
    -- changed plans while the operation was running. Only settle_lease can
    -- create the transaction-local `settling` state.
    IF p_kind = 'usage'
       AND p_request->>'lease_id'
            ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
    THEN
        SELECT lease.minimum_balance
        INTO v_settling_minimum
        FROM bursar.credit_leases AS lease
        WHERE lease.id = (p_request->>'lease_id')::uuid
          AND lease.account_id = v_account
          AND lease.status = 'settling'
        FOR UPDATE;
    END IF;

    IF v_settling_minimum IS NOT NULL THEN
        v_policy_minimum := v_settling_minimum;
    ELSE
        BEGIN
            SELECT minimum_balance
            INTO v_policy_minimum
            FROM bursar.effective_subject_policy(
                p_subject_id,
                p_operation
            );

            v_policy_minimum := COALESCE(v_policy_minimum, 0);
        EXCEPTION
            WHEN undefined_function THEN
                v_policy_minimum := 0;
        END;
    END IF;

    IF p_minimum_balance IS NULL THEN
        p_minimum_balance := v_policy_minimum;
    ELSIF NOT bursar.is_credit_numeric(p_minimum_balance)
          OR (
              v_settling_minimum IS NULL
              AND p_minimum_balance < v_policy_minimum
          )
          OR (
              v_settling_minimum IS NOT NULL
              AND p_minimum_balance <> v_settling_minimum
          )
    THEN
        RETURN QUERY
        SELECT NULL::uuid, v_balance, false, 'policy_mismatch', NULL::numeric, NULL::text;
        RETURN;
    END IF;

    IF p_amount > 0 THEN
        v_revision := p_catalog_revision_id;

        IF v_revision IS NULL THEN
            SELECT id
            INTO v_revision
            FROM bursar.catalog_revisions
            WHERE status = 'active';
        END IF;

        v_bucket_key := p_bucket_key;

        IF v_bucket_key IS NULL
           OR (
               v_bucket_key = 'default'
               AND NOT EXISTS (
                   SELECT 1
                   FROM bursar.catalog_buckets
                   WHERE catalog_revision_id = v_revision
                     AND bucket_key = 'default'
               )
           )
        THEN
            SELECT bucket_key
            INTO v_bucket_key
            FROM bursar.catalog_buckets
            WHERE catalog_revision_id = v_revision
              AND is_default;
        END IF;

        SELECT *
        INTO v_bucket
        FROM bursar.catalog_buckets
        WHERE catalog_revision_id = v_revision
          AND bucket_key = v_bucket_key;

        IF NOT FOUND THEN
            RETURN QUERY
            SELECT NULL::uuid, NULL::numeric, false, 'missing_catalog_bucket', NULL::numeric, NULL::text;
            RETURN;
        END IF;

        v_effective_expiry := p_expires_at;

        IF v_effective_expiry IS NULL THEN
            v_effective_expiry := bursar.expiry_policy_at(
                p_subject_id,
                v_revision,
                v_bucket.expiry_policy,
                now(),
                NULL
            );
        ELSIF v_effective_expiry <= now() THEN
            RETURN QUERY
            SELECT NULL::uuid, NULL::numeric, false, 'invalid_expiry', NULL::numeric, NULL::text;
            RETURN;
        END IF;
    ELSE
        -- Administrative adjustments may intentionally target one bucket
        -- (for example replacing unused subscription-cycle credits). Usage,
        -- expiry, revocation, and clawbacks retain their own allocation rules.
        IF p_kind = 'adjustment' AND p_bucket_key IS NOT NULL THEN
            v_debit_bucket_key := p_bucket_key;
        END IF;

        SELECT COALESCE(sum(granted - consumed), 0),
               COALESCE(sum(granted - consumed) FILTER (
                   WHERE v_debit_bucket_key IS NULL
                      OR bucket_key = v_debit_bucket_key
               ), 0)
        INTO v_available, v_target_available
        FROM bursar.credit_lots
        WHERE account_id = v_account
          AND consumed < granted
          AND (expires_at IS NULL OR expires_at > now());

        -- Every discretionary debit must preserve admitted lease holds.
        -- Refund clawbacks remain an explicit debt-producing exception below.
        IF p_kind <> 'refund_clawback' THEN
            SELECT COALESCE(
                sum(lease.reserved_amount - lease.reserved_allowance),
                0
            )
            INTO v_reserved
            FROM bursar.credit_leases AS lease
            WHERE lease.account_id = v_account
              AND lease.status = 'active'
              AND lease.expires_at > now();
        END IF;

        IF p_kind <> 'refund_clawback'
           AND (
               v_balance + p_amount - v_reserved < p_minimum_balance
               OR (
                   p_minimum_balance >= 0
                   AND (
                       v_available - v_reserved < -p_amount
                       OR v_target_available < -p_amount
                   )
               )
           )
        THEN
            RETURN QUERY
            SELECT NULL::uuid, v_balance, false, 'insufficient_credits', NULL::numeric, NULL::text;
            RETURN;
        END IF;

        v_revision := p_catalog_revision_id;

        IF v_revision IS NOT NULL
           AND NOT EXISTS (
               SELECT 1
               FROM bursar.catalog_revisions
               WHERE id = v_revision
           )
        THEN
            RETURN QUERY
            SELECT NULL::uuid, v_balance, false, 'missing_catalog_revision', NULL::numeric, NULL::text;
            RETURN;
        END IF;

        IF v_revision IS NULL THEN
            SELECT catalog_revision_id
            INTO v_revision
            FROM bursar.account_plan_assignments
            WHERE account_id = v_account
              AND starts_at <= now()
              AND (ends_at IS NULL OR ends_at > now());
        END IF;

        IF v_revision IS NULL THEN
            SELECT id
            INTO v_revision
            FROM bursar.catalog_revisions
            WHERE status = 'active';
        END IF;
    END IF;

    IF NOT bursar.is_credit_numeric(v_balance + p_amount) THEN
        RETURN QUERY
        SELECT NULL::uuid, v_balance, false, 'balance_out_of_range', NULL::numeric, NULL::text;
        RETURN;
    END IF;

    PERFORM set_config('bursar.mutation_context', 'internal', true);

    INSERT INTO bursar.credit_ledger_entries(
        account_id,
        kind,
        amount,
        balance_after,
        lifetime_purchased_after,
        resolved_bucket_key,
        catalog_revision_id,
        idempotency_key,
        request_digest,
        operation,
        metadata
    )
    VALUES (
        v_account,
        p_kind,
        p_amount,
        v_balance + p_amount,
        v_lifetime_purchased,
        v_bucket_key,
        v_revision,
        p_idempotency_key,
        v_digest,
        p_operation,
        COALESCE(p_request, '{}'::jsonb)
    )
    RETURNING
        credit_ledger_entries.id,
        credit_ledger_entries.balance_after
    INTO v_entry, v_balance;

    UPDATE bursar.credit_accounts
    SET balance = v_balance,
        lifetime_purchased = v_lifetime_purchased,
        version = version + 1
    WHERE id = v_account;

    IF p_amount < 0 THEN
        v_remaining := -p_amount;

        FOR v_lot IN
            SELECT id, granted - consumed AS available
            FROM bursar.credit_lots
            WHERE account_id = v_account
              AND consumed < granted
              AND (expires_at IS NULL OR expires_at > now())
              AND (
                  v_debit_bucket_key IS NULL
                  OR bucket_key = v_debit_bucket_key
              )
            ORDER BY priority, expires_at NULLS LAST, created_at, id
            FOR UPDATE
        LOOP
            v_take := LEAST(v_remaining, v_lot.available);

            UPDATE bursar.credit_lots
            SET consumed = consumed + v_take
            WHERE id = v_lot.id;

            INSERT INTO bursar.credit_lot_allocations(
                debit_entry_id,
                lot_id,
                amount,
                allocation_kind
            )
            VALUES (
                v_entry,
                v_lot.id,
                v_take,
                CASE p_kind
                    WHEN 'expiry' THEN 'expiry'
                    WHEN 'revocation' THEN 'revocation'
                    WHEN 'refund_clawback' THEN 'clawback'
                    ELSE 'spend'
                END
            )
            RETURNING id INTO v_allocation_id;

            v_source_remaining := v_take;

            FOR v_source IN
                SELECT
                    source.id,
                    source.amount
                        - COALESCE(allocated.amount, 0)
                        + COALESCE(restored.amount, 0) AS available
                FROM bursar.credit_lot_sources AS source
                LEFT JOIN LATERAL (
                    SELECT sum(source_allocation.amount) AS amount
                    FROM bursar.credit_lot_source_allocations
                        AS source_allocation
                    WHERE source_allocation.lot_source_id = source.id
                ) AS allocated ON true
                LEFT JOIN LATERAL (
                    SELECT sum(source_restoration.amount) AS amount
                    FROM bursar.credit_lot_source_restorations
                        AS source_restoration
                    JOIN bursar.credit_lot_source_allocations
                        AS source_allocation
                      ON source_allocation.id =
                         source_restoration.source_allocation_id
                    WHERE source_allocation.lot_source_id = source.id
                ) AS restored ON true
                WHERE source.lot_id = v_lot.id
                  AND source.amount
                        - COALESCE(allocated.amount, 0)
                        + COALESCE(restored.amount, 0) > 0
                ORDER BY source.created_at, source.id
                FOR UPDATE OF source
            LOOP
                v_source_take := LEAST(
                    v_source_remaining,
                    v_source.available
                );

                INSERT INTO bursar.credit_lot_source_allocations(
                    lot_allocation_id,
                    lot_source_id,
                    amount
                )
                VALUES (
                    v_allocation_id,
                    v_source.id,
                    v_source_take
                );

                v_source_remaining :=
                    v_source_remaining - v_source_take;
                EXIT WHEN v_source_remaining <= 0;
            END LOOP;

            IF v_source_remaining > 0 THEN
                RAISE EXCEPTION 'credit lot source balance mismatch'
                    USING ERRCODE = '23514';
            END IF;

            v_remaining := v_remaining - v_take;
            EXIT WHEN v_remaining <= 0;
        END LOOP;

        IF v_remaining > 0 THEN
            INSERT INTO bursar.credit_unallocated_debits(
                ledger_entry_id,
                account_id,
                amount,
                reason
            )
            VALUES (
                v_entry,
                v_account,
                v_remaining,
                CASE p_kind
                    WHEN 'refund_clawback' THEN 'refund_debt'
                    ELSE 'credit_line'
                END
            );
        END IF;
    ELSE
        -- Positive credit first repays an existing negative balance. Only the
        -- portion that increases spendable balance becomes a new lot.
        v_debt_repayment := LEAST(p_amount, GREATEST(-(
            v_balance - p_amount
        ), 0));
        v_lot_amount := p_amount - v_debt_repayment;

        IF v_debt_repayment > 0 THEN
            INSERT INTO bursar.credit_debt_repayments(
                ledger_entry_id,
                account_id,
                amount
            )
            VALUES (v_entry, v_account, v_debt_repayment);
        END IF;

        IF v_lot_amount > 0 THEN
            v_source_type := CASE p_kind
                WHEN 'purchase' THEN 'topup'
                WHEN 'grant' THEN 'grant_program'
                WHEN 'refund' THEN 'refund'
                WHEN 'adjustment' THEN 'adjustment'
                ELSE 'ledger'
            END;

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
                v_bucket_key,
                v_bucket.priority,
                v_lot_amount,
                v_effective_expiry,
                v_bucket.expiry_policy,
                v_source_type
            )
            RETURNING id INTO v_lot_id;

            INSERT INTO bursar.credit_lot_sources(
                lot_id,
                ledger_entry_id,
                amount,
                source_type
            )
            VALUES (
                v_lot_id,
                v_entry,
                v_lot_amount,
                v_source_type
            );
        END IF;
    END IF;

    RETURN QUERY
    SELECT v_entry, v_balance, false, NULL::text, v_lifetime_purchased, v_bucket_key;
END
$$;

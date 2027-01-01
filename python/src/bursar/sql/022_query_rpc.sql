-- Migration: 022_query_rpc.sql
-- Purpose: Define tenant-scoped credit, billing, catalog, plan, quota, and report reads.
-- Depends on: All credit, billing, catalog, plan, allowance, quota, and checkout tables.
-- Security: Tenant reads use caller privileges and forced RLS. Keep payloads,
--   checkout sessions and provider proof resolution behind narrow entry points.
--
-- Contents
--   1. Credit balances, entitlements, and usage reports
--   2. Billing and catalog lookups
--   3. Credit operation and lease detail
--   4. Plan, allowance, and quota state
--   5. Checkout, subscription-change, invoice, and recharge lookups

-- ---------------------------------------------------------------------------
-- 1. Credit balances, entitlements, and usage reports
-- ---------------------------------------------------------------------------

-- Return active and funded historical bucket balances excluding expired lots;
-- account-level lease reservations are not allocated to buckets here.

CREATE FUNCTION bursar.get_credit_bucket_balances(
    p_subject_id uuid
)
RETURNS TABLE (
    bucket_key text,
    label text,
    priority integer,
    expires boolean,
    balance numeric
)
LANGUAGE sql
STABLE
SET search_path TO ''
AS $$
    WITH active_buckets AS (
        SELECT
            bucket.bucket_key,
            bucket.priority,
            bucket.expiry_policy->>'type' <> 'never' AS expires
        FROM bursar.catalog_buckets AS bucket
        JOIN bursar.catalog_history AS revision
          ON revision.id = bucket.catalog_revision_id
         AND revision.status = 'active'
    ),
    balances AS (
        SELECT
            lot.bucket_key,
            sum(lot.granted - lot.consumed) AS balance
        FROM bursar.credit_lots AS lot
        JOIN bursar.credit_accounts AS account
          ON account.id = lot.account_id
        WHERE account.subject_id = p_subject_id
          AND lot.consumed < lot.granted
          AND (lot.expires_at IS NULL OR lot.expires_at > now())
        GROUP BY lot.bucket_key
    ),
    all_keys AS (
        SELECT active_buckets.bucket_key FROM active_buckets
        UNION
        SELECT balances.bucket_key FROM balances
    )
    SELECT
        all_keys.bucket_key,
        initcap(replace(all_keys.bucket_key, '_', ' ')),
        COALESCE(
            active_buckets.priority,
            historical_bucket.priority,
            2147483647
        ),
        COALESCE(
            active_buckets.expires,
            historical_bucket.expires,
            false
        ),
        COALESCE(balances.balance, 0)
    FROM all_keys
    LEFT JOIN active_buckets USING (bucket_key)
    LEFT JOIN balances USING (bucket_key)
    LEFT JOIN LATERAL (
        SELECT
            bucket.priority,
            bucket.expiry_policy->>'type' <> 'never' AS expires
        FROM bursar.catalog_buckets AS bucket
        JOIN bursar.catalog_history AS revision
          ON revision.id = bucket.catalog_revision_id
        WHERE bucket.bucket_key = all_keys.bucket_key
        ORDER BY revision.revision_no DESC
        LIMIT 1
    ) AS historical_bucket ON active_buckets.bucket_key IS NULL
    ORDER BY
        COALESCE(active_buckets.priority, historical_bucket.priority, 2147483647),
        all_keys.bucket_key
$$;

-- Resolve typed feature values from the subject's effective plan at one instant,
-- falling back to catalog defaults without crossing tenant or revision scope.
CREATE FUNCTION bursar.get_subject_entitlements(
    p_subject_id uuid,
    p_at timestamptz DEFAULT now()
)
RETURNS TABLE (
    feature_key text,
    feature_type text,
    feature_value jsonb,
    catalog_revision_id uuid,
    plan_key text,
    value_source text
)
LANGUAGE sql
STABLE
SET search_path TO ''
AS $$
    WITH assigned AS (
        SELECT
            assignment.catalog_revision_id,
            assignment.plan_key
        FROM bursar.credit_accounts AS account
        JOIN bursar.account_plan_assignments AS assignment
          ON assignment.account_id = account.id
        WHERE account.subject_id = p_subject_id
          AND assignment.starts_at <= p_at
        LIMIT 1
    ),
    catalog_context AS (
        SELECT
            COALESCE(
                assigned.catalog_revision_id,
                active_revision.id
            ) AS catalog_revision_id,
            assigned.plan_key
        FROM (
            SELECT id
            FROM bursar.catalog_history
            WHERE status = 'active'
        ) AS active_revision
        FULL JOIN assigned ON true
        LIMIT 1
    )
    SELECT
        feature.feature_key,
        feature.value_type,
        COALESCE(plan_feature.feature_value, feature.default_value),
        context.catalog_revision_id,
        context.plan_key,
        CASE
            WHEN plan_feature.feature_key IS NULL THEN 'default'
            ELSE 'plan'
        END
    FROM catalog_context AS context
    JOIN bursar.catalog_entitlement_features AS feature
      ON feature.catalog_revision_id = context.catalog_revision_id
    LEFT JOIN bursar.catalog_plan_features AS plan_feature
      ON plan_feature.catalog_revision_id = context.catalog_revision_id
     AND plan_feature.plan_key = context.plan_key
     AND plan_feature.feature_key = feature.feature_key
    WHERE p_subject_id IS NOT NULL
      AND pg_catalog.isfinite(p_at) IS TRUE
    ORDER BY feature.feature_key
$$;

CREATE FUNCTION bursar.get_subject_feature(p_tenant_slug text, p_subject_id uuid, p_feature_key text)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_settings text[] := bursar.bind_host_tenant(p_tenant_slug);
    v_value jsonb;
BEGIN
    SELECT entitlement.feature_value INTO v_value
    FROM bursar.get_subject_entitlements(p_subject_id) AS entitlement
    WHERE entitlement.feature_key = p_feature_key;
    PERFORM bursar.restore_host_tenant(v_settings);
    RETURN v_value;
END
$$;

-- Return bounded aggregate and edge rows for the current tenant's usage interval.
CREATE FUNCTION bursar.usage_analytics_slice(
    p_start timestamptz,
    p_end timestamptz
)
RETURNS TABLE (
    usage_day date,
    account_id uuid,
    model text,
    charged numeric,
    charge_count bigint
)
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path TO ''
AS $$
BEGIN
    PERFORM bursar.check_usage_backend('postgres');
    RETURN QUERY
    WITH bounds AS (
        SELECT
            CASE
                WHEN p_start = (
                    date_trunc('day', p_start AT TIME ZONE 'UTC')
                    AT TIME ZONE 'UTC'
                )
                THEN p_start
                ELSE (
                    date_trunc('day', p_start AT TIME ZONE 'UTC')
                    + interval '1 day'
                ) AT TIME ZONE 'UTC'
            END AS full_start,
            (
                date_trunc('day', p_end AT TIME ZONE 'UTC')
                AT TIME ZONE 'UTC'
            ) AS full_end
        WHERE pg_catalog.isfinite(p_start) IS TRUE
          AND pg_catalog.isfinite(p_end) IS TRUE
          AND p_end > p_start
    ),
    complete_days AS (
        SELECT
            rollup.usage_day,
            rollup.account_id,
            NULLIF(rollup.model_key, '') AS model,
            sum(rollup.charged) AS charged,
            sum(rollup.charge_count)::bigint AS charge_count
        FROM bursar.usage_daily_rollups AS rollup
        CROSS JOIN bounds
        WHERE bounds.full_start < bounds.full_end
          AND rollup.usage_day
                >= (bounds.full_start AT TIME ZONE 'UTC')::date
          AND rollup.usage_day
                < (bounds.full_end AT TIME ZONE 'UTC')::date
        GROUP BY
            rollup.usage_day,
            rollup.account_id,
            rollup.model_key
    ),
    -- Keep the time range on the charge index bounded to the partial days.
    -- When no full UTC day fits, read the original interval exactly once.
    edges AS (
        SELECT p_start AS starts_at, least(p_end, full_start) AS ends_at
        FROM bounds WHERE p_start < full_start
        UNION ALL
        SELECT full_end, p_end
        FROM bounds WHERE full_start <= full_end AND full_end < p_end
    ),
    edge_rows AS (
        SELECT
            (charge.event_at AT TIME ZONE 'UTC')::date AS usage_day,
            charge.account_id,
            payload.model,
            sum(charge.charged) AS charged,
            count(*) AS charge_count
        FROM edges
        JOIN bursar.credit_usage_charges AS charge
          ON charge.event_at >= edges.starts_at
         AND charge.event_at < edges.ends_at
         AND charge.billing_disposition = 'billable'
        LEFT JOIN bursar.usage_charge_payloads AS payload
          ON payload.charge_id = charge.id
         AND payload.event_at = charge.event_at
        GROUP BY
            (charge.event_at AT TIME ZONE 'UTC')::date,
            charge.account_id,
            payload.model
    )
    SELECT * FROM complete_days
    UNION ALL
    SELECT * FROM edge_rows;
END
$$;

-- Page one subject's monetary ledger by stable created-at/ID cursor with optional
-- entry-type, time-range, and usage-only filters.
CREATE FUNCTION bursar.list_ledger(
    p_subject_id uuid,
    p_after_created_at timestamptz DEFAULT NULL,
    p_after_id uuid DEFAULT NULL,
    p_page_size integer DEFAULT 50,
    p_entry_types text [] DEFAULT NULL,
    p_from_at timestamptz DEFAULT NULL,
    p_to_at timestamptz DEFAULT NULL,
    p_usage_only boolean DEFAULT FALSE
)
RETURNS TABLE (
    entry_id uuid,
    account_id uuid,
    actor_user_id uuid,
    amount numeric,
    entry_type text,
    operation text,
    reference_entry_id uuid,
    idempotency_key text,
    metadata jsonb,
    created_at timestamptz
)
LANGUAGE sql
STABLE
SET search_path TO ''
AS $$
    SELECT
        entry.id,
        entry.account_id,
        account.subject_id,
        entry.amount,
        entry.kind::text,
        entry.operation,
        entry.reference_entry_id,
        entry.idempotency_key,
        entry.metadata,
        entry.created_at
    FROM bursar.credit_ledger_entries AS entry
    JOIN bursar.credit_accounts AS account
      ON account.id = entry.account_id
    WHERE account.subject_id=p_subject_id
      AND p_subject_id IS NOT NULL
      -- SDKs fetch one look-ahead row to determine whether a cursor follows.
      AND p_page_size BETWEEN 1 AND 201
      AND (
          p_entry_types IS NULL
          OR (
              array_ndims(p_entry_types) = 1
              AND cardinality(p_entry_types) BETWEEN 1 AND 10
              AND NOT EXISTS (
                  SELECT 1
                  FROM unnest(p_entry_types) AS requested(entry_type)
                  WHERE NOT bursar.is_nonempty_bounded_text(
                      requested.entry_type,
                      64
                  )
                     OR requested.entry_type NOT IN (
                         'grant', 'purchase', 'usage', 'expiry',
                         'revocation', 'refund', 'refund_clawback',
                         'adjustment'
                     )
              )
              AND entry.kind::text = ANY(p_entry_types)
          )
      )
      AND (
          NOT p_usage_only
          OR entry.kind = 'usage'
      )
      AND (p_from_at IS NULL OR entry.created_at >= p_from_at)
      AND (p_to_at IS NULL OR entry.created_at < p_to_at)
      AND (
          p_from_at IS NULL
          OR pg_catalog.isfinite(p_from_at) IS TRUE
      )
      AND (
          p_to_at IS NULL
          OR pg_catalog.isfinite(p_to_at) IS TRUE
      )
      AND (p_from_at IS NULL OR p_to_at IS NULL OR p_from_at < p_to_at)
      AND (
          (p_after_created_at IS NULL AND p_after_id IS NULL)
          OR (
              p_after_created_at IS NOT NULL AND p_after_id IS NOT NULL
              AND pg_catalog.isfinite(p_after_created_at) IS TRUE
              AND (entry.created_at,entry.id)
                    < (p_after_created_at,p_after_id)
          )
      )
    ORDER BY entry.created_at DESC,entry.id DESC
    LIMIT p_page_size
$$;

-- Fetch one exact ledger entry only when it belongs to the supplied subject.
CREATE FUNCTION bursar.get_ledger_entry(
    p_subject_id uuid,
    p_entry_id uuid
)
RETURNS TABLE (
    entry_id uuid,
    account_id uuid,
    actor_user_id uuid,
    amount numeric,
    entry_type text,
    operation text,
    reference_entry_id uuid,
    idempotency_key text,
    metadata jsonb,
    created_at timestamptz
)
LANGUAGE sql
STABLE
SET search_path TO ''
AS $$
    SELECT
        entry.id,
        entry.account_id,
        account.subject_id,
        entry.amount,
        entry.kind::text,
        entry.operation,
        entry.reference_entry_id,
        entry.idempotency_key,
        entry.metadata,
        entry.created_at
    FROM bursar.credit_ledger_entries AS entry
    JOIN bursar.credit_accounts AS account
      ON account.id = entry.account_id
    WHERE account.subject_id = p_subject_id
      AND entry.id = p_entry_id
$$;

-- Usage history is sourced from the usage-charge journal rather than the
-- monetary ledger. This keeps allowance-covered events visible without
-- fabricating a zero-value ledger entry.
-- Page one subject's billable and optionally record-only usage by event-time cursor.
CREATE FUNCTION bursar.list_usage_charges(
    p_subject_id uuid,
    p_after_event_at timestamptz DEFAULT NULL,
    p_after_id uuid DEFAULT NULL,
    p_page_size integer DEFAULT 100,
    p_from_at timestamptz DEFAULT NULL,
    p_to_at timestamptz DEFAULT NULL,
    p_include_record_only boolean DEFAULT TRUE
)
RETURNS TABLE (
    usage_id uuid,
    account_id uuid,
    operation text,
    requested numeric,
    charged numeric,
    allowance_covered numeric,
    billing_disposition text,
    feature text,
    model text,
    region text,
    event_at timestamptz,
    idempotency_key text,
    metadata jsonb,
    created_at timestamptz
)
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path TO ''
AS $$
BEGIN
    PERFORM bursar.check_usage_backend('postgres');
    RETURN QUERY
    SELECT
        charge.id,
        charge.account_id,
        charge.operation,
        charge.requested::numeric,
        charge.charged::numeric,
        charge.allowance_covered::numeric,
        charge.billing_disposition,
        payload.feature,
        payload.model,
        payload.region,
        charge.event_at,
        charge.idempotency_key,
        COALESCE(payload.metadata, '{}'::jsonb),
        charge.created_at
    FROM bursar.credit_usage_charges AS charge
    JOIN bursar.credit_accounts AS account
      ON account.id = charge.account_id
    LEFT JOIN bursar.usage_charge_payloads AS payload
      ON payload.charge_id = charge.id
     AND payload.event_at = charge.event_at
    WHERE account.subject_id = p_subject_id
      AND p_subject_id IS NOT NULL
      -- SDKs fetch one look-ahead row to determine whether a cursor follows.
      AND p_page_size BETWEEN 1 AND 201
      AND (p_from_at IS NULL OR charge.event_at >= p_from_at)
      AND (p_to_at IS NULL OR charge.event_at < p_to_at)
      AND (
          p_from_at IS NULL
          OR pg_catalog.isfinite(p_from_at) IS TRUE
      )
      AND (
          p_to_at IS NULL
          OR pg_catalog.isfinite(p_to_at) IS TRUE
      )
      AND (p_from_at IS NULL OR p_to_at IS NULL OR p_from_at < p_to_at)
      AND (p_include_record_only OR charge.billing_disposition = 'billable')
      AND (
          (p_after_event_at IS NULL AND p_after_id IS NULL)
          OR (
              p_after_event_at IS NOT NULL AND p_after_id IS NOT NULL
              AND pg_catalog.isfinite(p_after_event_at) IS TRUE
              AND (charge.event_at, charge.id)
                    < (p_after_event_at, p_after_id)
          )
      )
    ORDER BY charge.event_at DESC, charge.id DESC
    LIMIT p_page_size;
END
$$;

-- Read retained billable charges for exact caller-supplied references.
CREATE FUNCTION bursar.list_usage_charges_by_reference(
    p_subject_id uuid,
    p_reference_type text,
    p_reference_ids text[]
)
RETURNS TABLE (
    usage_id uuid,
    account_id uuid,
    operation text,
    requested numeric,
    charged numeric,
    allowance_covered numeric,
    billing_disposition text,
    feature text,
    model text,
    region text,
    event_at timestamptz,
    idempotency_key text,
    metadata jsonb,
    created_at timestamptz
)
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path TO ''
AS $$
BEGIN
    PERFORM bursar.check_usage_backend('postgres');
    RETURN QUERY
    SELECT
        charge.id,
        charge.account_id,
        charge.operation,
        charge.requested::numeric,
        charge.charged::numeric,
        charge.allowance_covered::numeric,
        charge.billing_disposition,
        payload.feature,
        payload.model,
        payload.region,
        charge.event_at,
        charge.idempotency_key,
        payload.metadata,
        charge.created_at
    FROM (SELECT DISTINCT pg_catalog.unnest(p_reference_ids) AS ref_id) AS refs
    JOIN bursar.usage_charge_payloads AS payload
      ON payload.tenant_id = bursar.current_tenant_id()
     AND pg_catalog.hashtext(COALESCE(payload.metadata ->> 'referenceId', payload.metadata ->> 'reference_id'))
         = pg_catalog.hashtext(refs.ref_id)
     AND COALESCE(payload.metadata ->> 'referenceId', payload.metadata ->> 'reference_id') = refs.ref_id
     AND COALESCE(payload.metadata ->> 'referenceType', payload.metadata ->> 'reference_type') = p_reference_type
    JOIN bursar.credit_usage_charges AS charge
      ON charge.tenant_id = payload.tenant_id
     AND charge.id = payload.charge_id
     AND charge.event_at = payload.event_at
    JOIN bursar.credit_accounts AS account
      ON account.tenant_id = charge.tenant_id
     AND account.id = charge.account_id
    WHERE account.subject_id = p_subject_id
      AND charge.billing_disposition = 'billable'
    ORDER BY charge.event_at DESC, charge.id DESC;
END
$$;

COMMENT ON FUNCTION bursar.list_usage_charges_by_reference(uuid, text, text[])
IS 'Return retained billable charges for one tenant subject and exact reference type and IDs, newest first.';

-- Aggregate charged usage with an optional bound applied in PostgreSQL.
CREATE FUNCTION bursar.spend_by_user(
    p_start timestamptz,
    p_end timestamptz,
    p_limit integer DEFAULT NULL
)
RETURNS TABLE (subject_id uuid, total_spend numeric, charge_count bigint)
LANGUAGE plpgsql STABLE SET search_path TO '' AS $$
BEGIN
    IF p_limit IS NOT NULL AND (p_limit < 1 OR p_limit > 10000) THEN
        RAISE EXCEPTION 'limit must be between 1 and 10000' USING ERRCODE = '22023';
    END IF;
    RETURN QUERY
    SELECT account.subject_id, sum(usage.charged), sum(usage.charge_count)::bigint
    FROM bursar.usage_analytics_slice(p_start, p_end) AS usage
    JOIN bursar.credit_accounts AS account ON account.id = usage.account_id
    GROUP BY account.subject_id
    ORDER BY sum(usage.charged) DESC, account.subject_id
    LIMIT p_limit;
END
$$;

-- Aggregate charged usage by model for the current tenant and half-open interval.
CREATE FUNCTION bursar.spend_by_model(
    p_start timestamptz,
    p_end timestamptz
)
RETURNS TABLE (
    model text,
    total_spend numeric,
    charge_count bigint
)
LANGUAGE sql STABLE SET search_path TO '' AS $$
    SELECT
        COALESCE(model, 'unknown'),
        sum(charged),
        sum(charge_count)::bigint
    FROM bursar.usage_analytics_slice(p_start, p_end)
    GROUP BY COALESCE(model, 'unknown')
    ORDER BY sum(charged) DESC, COALESCE(model, 'unknown')
$$;

-- Aggregate exact charged usage into UTC calendar days for the current tenant.
CREATE FUNCTION bursar.daily_spend(
    p_start timestamptz,
    p_end timestamptz
)
RETURNS TABLE (
    day date,
    total_spend numeric,
    charge_count bigint
)
LANGUAGE sql STABLE SET search_path TO '' AS $$
    SELECT usage_day, sum(charged), sum(charge_count)::bigint
    FROM bursar.usage_analytics_slice(p_start, p_end)
    GROUP BY usage_day
    ORDER BY usage_day
$$;

-- Return one tenant-wide usage summary over the requested half-open interval.
CREATE FUNCTION bursar.aggregate_usage_stats(
    p_start timestamptz,
    p_end timestamptz
)
RETURNS TABLE (
    total_credits_consumed numeric,
    active_users bigint,
    avg_daily_spend numeric,
    top_model text,
    top_user uuid
)
LANGUAGE sql
STABLE
SET search_path TO ''
AS $$
    WITH usage AS (
        SELECT
            slice.charged,
            slice.charge_count,
            slice.model,
            account.subject_id
        FROM bursar.usage_analytics_slice(p_start, p_end) AS slice
        JOIN bursar.credit_accounts AS account
          ON account.id = slice.account_id
    ),
    totals AS (
        SELECT
            COALESCE(sum(charged), 0) AS consumed,
            count(DISTINCT subject_id) AS users
        FROM usage
    ),
    model_rank AS (
        SELECT
            COALESCE(model, 'unknown') AS model,
            sum(charged) AS spend
        FROM usage
        GROUP BY COALESCE(model, 'unknown')
        ORDER BY spend DESC, model
        LIMIT 1
    ),
    user_rank AS (
        SELECT subject_id, sum(charged) AS spend
        FROM usage
        GROUP BY subject_id
        ORDER BY spend DESC, subject_id
        LIMIT 1
    )
    SELECT
        totals.consumed,
        totals.users,
        totals.consumed / greatest(
            ceil(
                extract(epoch FROM (p_end - p_start)) / 86400
            ),
            1
        ),
        (SELECT model FROM model_rank),
        (SELECT subject_id FROM user_rank)
    FROM totals
    WHERE pg_catalog.isfinite(p_start) IS TRUE
      AND pg_catalog.isfinite(p_end) IS TRUE
      AND p_end > p_start
$$;

-- ---------------------------------------------------------------------------
-- 2. Billing and catalog lookups
-- ---------------------------------------------------------------------------

-- Two disjoint lookup paths let PostgreSQL use the subject and provider
-- indexes independently, including with a cached generic plan. Mixed or
-- incomplete identities return no rows. Keep customer metadata private.
CREATE FUNCTION bursar.get_billing_customer(
    p_subject_id uuid,
    p_provider text DEFAULT NULL,
    p_provider_customer_id text DEFAULT NULL
)
RETURNS TABLE (subject_id uuid, provider text, provider_customer_id text, email text)
LANGUAGE sql STABLE SET search_path TO '' AS $$
    SELECT c.subject_id, c.provider, c.provider_customer_id, c.email
    FROM bursar.billing_customers AS c
    WHERE c.subject_id = p_subject_id AND p_provider_customer_id IS NULL
      AND (p_provider IS NULL OR (bursar.is_nonempty_bounded_text(p_provider, 100) AND c.provider = p_provider))
    UNION ALL
    SELECT c.subject_id, c.provider, c.provider_customer_id, c.email
    FROM bursar.billing_customers AS c
    WHERE p_subject_id IS NULL AND c.provider = p_provider
      AND bursar.is_nonempty_bounded_text(p_provider, 100)
      AND bursar.is_nonempty_bounded_text(p_provider_customer_id, 255)
      AND c.provider_customer_id = p_provider_customer_id
    ORDER BY provider
$$;

-- Select a subject's subscriptions or one exact provider subscription.
CREATE FUNCTION bursar.list_billing_subscriptions(
    p_subject_id uuid,
    p_provider text DEFAULT NULL,
    p_provider_subscription_id text DEFAULT NULL
)
RETURNS SETOF bursar.subscription_details
LANGUAGE sql STABLE SET search_path TO '' AS $$
    (
        SELECT s.*
        FROM bursar.subscription_details AS s
        WHERE s.subject_id = p_subject_id AND p_provider IS NULL AND p_provider_subscription_id IS NULL
        ORDER BY s.created_at, s.id
    )
    UNION ALL
    SELECT s.*
    FROM bursar.subscription_details AS s
    WHERE p_subject_id IS NULL AND s.provider = p_provider
      AND bursar.is_nonempty_bounded_text(p_provider, 100)
      AND bursar.is_nonempty_bounded_text(p_provider_subscription_id, 255)
      AND s.provider_subscription_id = p_provider_subscription_id
$$;

-- Resolve one environment-scoped provider payment for the current tenant.
CREATE FUNCTION bursar.get_billing_payment_by_provider(
    p_provider text,
    p_provider_payment_id text
)
RETURNS TABLE (
    id uuid, subject_id uuid, provider text, provider_payment_id text, provider_invoice_id text,
    amount_minor bigint, tax_minor bigint, currency text, purpose text, status bursar.billing_payment_status,
    provider_updated_at timestamptz, metadata jsonb
)
LANGUAGE sql STABLE SET search_path TO '' AS $$
    SELECT payment.id, payment.subject_id, payment.provider, payment.provider_payment_id, payment.provider_invoice_id,
           payment.amount_minor, payment.tax_minor, payment.currency, payment.purpose, payment.status,
           payment.provider_updated_at, payment.metadata
    FROM bursar.billing_payments AS payment
    WHERE payment.provider = p_provider AND payment.provider_payment_id = p_provider_payment_id
      AND bursar.is_nonempty_bounded_text(p_provider, 100)
      AND bursar.is_nonempty_bounded_text(p_provider_payment_id, 255)
$$;

-- Read enrollment, decision, policy window and pending attempt or provider defaults.
CREATE FUNCTION bursar.get_auto_recharge_status(p_subject_id uuid, p_provider text)
RETURNS TABLE (
    enabled boolean, state text, decision text, paused_reason text, provider text,
    topup_key text, provider_product_id text, quantity integer, threshold numeric,
    max_recharges integer, window_start timestamptz, window_end timestamptz,
    recharges_in_window integer, pending_attempt_id uuid
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT COALESCE(profile.enabled, false), COALESCE(profile.state, 'disabled'),
        bursar.auto_recharge_decision(p_subject_id), profile.paused_reason,
        COALESCE(CASE WHEN profile.enabled THEN profile.provider END, p_provider),
        topup.topup_key, ref.lookup_value,
        CASE WHEN profile.enabled THEN profile.quantity ELSE policy.quantity END,
        CASE WHEN profile.enabled THEN profile.threshold ELSE policy.balance_below END,
        policy.max_purchases, period.window_start, period.window_end, period.attempt_count,
        (SELECT attempt.id FROM bursar.billing_auto_recharge_attempts AS attempt
         WHERE attempt.subject_id = p_subject_id AND attempt.provider_environment = bursar.current_provider_environment()
           AND bursar.auto_recharge_attempt_is_open(attempt.state, attempt.created_at)
         ORDER BY attempt.created_at DESC LIMIT 1)
    FROM bursar.catalog_auto_recharge_policies AS policy
    JOIN bursar.catalog_revisions AS revision ON revision.id = policy.catalog_revision_id
      AND revision.tenant_id = policy.tenant_id AND revision.status = 'active'
    LEFT JOIN bursar.billing_auto_recharge_profiles AS profile ON profile.tenant_id = policy.tenant_id
      AND profile.subject_id = p_subject_id AND profile.provider_environment = bursar.current_provider_environment()
    JOIN bursar.catalog_topups AS topup ON topup.tenant_id = policy.tenant_id
      AND ((profile.enabled AND topup.id = profile.topup_id) OR
           (NOT COALESCE(profile.enabled, false) AND topup.catalog_revision_id = policy.catalog_revision_id
            AND topup.topup_key = policy.default_topup_key AND bursar.offer_is_available(topup.availability, NULL)))
    JOIN bursar.catalog_provider_refs AS ref ON ref.tenant_id = topup.tenant_id
      AND ref.catalog_revision_id = topup.catalog_revision_id AND ref.object_type = 'topup'
      AND ref.object_key = topup.topup_key AND ref.provider_environment = bursar.current_provider_environment()
      AND ref.provider = COALESCE(CASE WHEN profile.enabled THEN profile.provider END, p_provider)
    CROSS JOIN LATERAL bursar.auto_recharge_policy_window(
        p_subject_id, policy.period_unit, policy.period_count, policy.period_anchor, policy.period_timezone
    ) AS period
    WHERE EXISTS (
        SELECT 1 FROM bursar.catalog_topups AS available
        JOIN bursar.catalog_provider_refs AS available_ref ON available_ref.tenant_id = available.tenant_id
          AND available_ref.catalog_revision_id = available.catalog_revision_id
          AND available_ref.object_type = 'topup' AND available_ref.object_key = available.topup_key
          AND available_ref.provider = COALESCE(CASE WHEN profile.enabled THEN profile.provider END, p_provider)
          AND available_ref.provider_environment = bursar.current_provider_environment()
        WHERE available.tenant_id = policy.tenant_id AND available.catalog_revision_id = policy.catalog_revision_id
          AND available.topup_key = ANY(policy.eligible_topup_keys)
          AND bursar.offer_is_available(available.availability, NULL)
    )
$$;

CREATE FUNCTION bursar.list_due_auto_recharges(p_after uuid DEFAULT NULL, p_limit integer DEFAULT 100)
RETURNS TABLE (subject_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT profile.subject_id FROM bursar.billing_auto_recharge_profiles AS profile
    WHERE profile.provider_environment = bursar.current_provider_environment()
      AND profile.enabled AND (p_after IS NULL OR profile.subject_id > p_after)
      AND bursar.auto_recharge_decision(profile.subject_id) = 'due'
    ORDER BY profile.subject_id LIMIT greatest(0, least(COALESCE(p_limit, 100), 1000))
$$;

-- Resolve an active offer through one environment-specific provider reference.
CREATE FUNCTION bursar.resolve_catalog_offer(
    p_provider text,
    p_lookup_type text,
    p_lookup_value text,
    p_account_id uuid DEFAULT NULL,
    p_intent_id uuid DEFAULT NULL
)
RETURNS TABLE (
    id uuid, catalog_revision_id uuid, offer_key text, plan_id uuid, plan_key text,
    billing_unit text, billing_count integer, cycle_grant_amount numeric,
    cycle_grant_bucket_key text, cycle_grant_renewal text
)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_revision uuid; v_key text;
BEGIN
 IF p_intent_id IS NOT NULL THEN
   SELECT i.catalog_revision_id, i.product_key INTO v_revision, v_key
   FROM bursar.billing_checkout_intents i
   WHERE i.id = p_intent_id AND i.account_id = p_account_id
     AND i.provider = p_provider AND i.checkout_kind = 'subscription'
     AND i.provider_environment = bursar.current_provider_environment();
   IF NOT FOUND THEN
     RAISE EXCEPTION 'invalid checkout intent' USING ERRCODE = '22023';
   END IF;
 ELSE
   SELECT r.catalog_revision_id, r.object_key INTO v_revision, v_key
   FROM bursar.catalog_provider_refs AS r
   JOIN bursar.catalog_revisions AS cr ON cr.id = r.catalog_revision_id
   WHERE r.provider = p_provider
     AND r.provider_environment = bursar.current_provider_environment()
     AND r.lookup_type = p_lookup_type AND r.lookup_value = p_lookup_value
     AND r.object_type = 'offer' AND cr.published_at IS NOT NULL
   ORDER BY (cr.status = 'active') DESC, cr.revision_no DESC
   LIMIT 1;
   SELECT o.catalog_revision_id INTO v_revision
   FROM bursar.catalog_offers AS o
   JOIN bursar.catalog_revisions AS cr ON cr.id = o.catalog_revision_id
   WHERE cr.status = 'active' AND o.offer_key = v_key;
   IF NOT FOUND THEN
     SELECT r.catalog_revision_id INTO v_revision
     FROM bursar.catalog_provider_refs AS r
     JOIN bursar.catalog_revisions AS cr ON cr.id = r.catalog_revision_id
     WHERE r.provider = p_provider
       AND r.provider_environment = bursar.current_provider_environment()
       AND r.lookup_type = p_lookup_type AND r.lookup_value = p_lookup_value
       AND r.object_type = 'offer' AND cr.published_at IS NOT NULL
     ORDER BY cr.revision_no DESC LIMIT 1;
   END IF;
 END IF;
 RETURN QUERY
 SELECT o.id, o.catalog_revision_id, o.offer_key, plan.id, o.plan_key,
        o.billing_unit, o.billing_count, o.cycle_grant_amount::numeric,
        o.cycle_grant_bucket_key, o.cycle_grant_renewal
  FROM bursar.catalog_offers o
 JOIN bursar.catalog_plans AS plan
   ON plan.catalog_revision_id = o.catalog_revision_id AND plan.plan_key = o.plan_key
 WHERE bursar.is_nonempty_bounded_text(p_provider, 100)
   AND bursar.is_nonempty_bounded_text(p_lookup_type, 64)
   AND bursar.is_nonempty_bounded_text(p_lookup_value, 255)
    AND o.catalog_revision_id = v_revision AND o.offer_key = v_key
    AND (p_intent_id IS NULL OR EXISTS (
      SELECT 1 FROM bursar.catalog_provider_refs AS ref
      WHERE ref.catalog_revision_id = o.catalog_revision_id
        AND ref.object_type = 'offer' AND ref.object_key = o.offer_key
        AND ref.provider = p_provider
        AND ref.provider_environment = bursar.current_provider_environment()
        AND ref.lookup_type = p_lookup_type AND ref.lookup_value = p_lookup_value
    ));
 IF NOT FOUND AND p_intent_id IS NOT NULL THEN
   RAISE EXCEPTION 'checkout offer reference mismatch' USING ERRCODE = '22023';
 END IF;
END $$;

-- For a price lookup, use the active catalog. For a payment, first pin the
-- terms to any verified checkout, attempt or previous observation.
CREATE FUNCTION bursar.resolve_catalog_topup(
    p_provider text, p_lookup_type text, p_lookup_value text,
    p_subject_id uuid DEFAULT NULL, p_payment_id text DEFAULT NULL,
    p_intent_id uuid DEFAULT NULL, p_attempt_id uuid DEFAULT NULL,
    p_billing_event_id uuid DEFAULT NULL
) RETURNS SETOF bursar.catalog_topups
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE v_topup uuid; v_intent_revision uuid; v_intent_key text; v_attempt_topup uuid;
BEGIN
 IF NOT bursar.is_nonempty_bounded_text(p_provider, 100)
    OR NOT bursar.is_nonempty_bounded_text(p_lookup_type, 64)
    OR NOT bursar.is_nonempty_bounded_text(p_lookup_value, 255) THEN
   RETURN;
 END IF;
 IF p_payment_id IS NOT NULL THEN
   SELECT payment.topup_id INTO v_topup FROM bursar.billing_payments AS payment
   WHERE payment.subject_id = p_subject_id AND payment.provider = p_provider
     AND payment.provider_payment_id = p_payment_id
     AND payment.provider_environment = bursar.current_provider_environment();
 END IF;
 IF p_attempt_id IS NOT NULL THEN
   SELECT attempt.topup_id INTO v_attempt_topup
   FROM bursar.billing_auto_recharge_attempts AS attempt
   WHERE attempt.id = p_attempt_id AND attempt.subject_id = p_subject_id
     AND attempt.provider = p_provider
     AND attempt.provider_environment = bursar.current_provider_environment();
   IF NOT FOUND THEN
     p_attempt_id := NULL;
   ELSE
     IF v_topup IS NOT NULL AND v_topup <> v_attempt_topup
       THEN RAISE EXCEPTION 'invalid recharge attempt' USING ERRCODE='22023'; END IF;
     v_topup := v_attempt_topup;
   END IF;
 END IF;
 IF p_intent_id IS NOT NULL THEN
   SELECT intent.catalog_revision_id, intent.product_key INTO v_intent_revision, v_intent_key
   FROM bursar.billing_checkout_intents AS intent
   WHERE intent.id = p_intent_id AND intent.account_id = p_subject_id
     AND intent.provider = p_provider AND intent.checkout_kind = 'credit_topup'
     AND intent.provider_environment = bursar.current_provider_environment();
   IF NOT FOUND THEN RAISE EXCEPTION 'invalid checkout intent' USING ERRCODE='22023'; END IF;
 END IF;
 IF v_topup IS NULL AND p_intent_id IS NULL AND p_attempt_id IS NULL
    AND p_billing_event_id IS NOT NULL THEN
   SELECT event.resolved_topup_id INTO v_topup
   FROM bursar.billing_events AS event
   WHERE event.tenant_id = bursar.require_tenant_id()
     AND event.id = p_billing_event_id
     AND event.provider = p_provider
     AND event.provider_environment = bursar.current_provider_environment()
     AND event.event_type = 'payment.succeeded'
     AND event.status = 'processing'
     AND event.claim_expires_at > clock_timestamp()
     AND (event.subject_id IS NULL OR event.subject_id = p_subject_id)
     AND event.settlement_reference = 'payment:' || p_payment_id;
   IF NOT FOUND THEN RAISE EXCEPTION 'invalid purchase event' USING ERRCODE='22023'; END IF;
 END IF;
 RETURN QUERY
 SELECT topup.* FROM bursar.catalog_topups AS topup
 JOIN bursar.catalog_revisions AS revision ON revision.id = topup.catalog_revision_id
 JOIN bursar.catalog_provider_refs AS ref
   ON ref.catalog_revision_id = topup.catalog_revision_id
  AND ref.object_type = 'topup' AND ref.object_key = topup.topup_key
  AND ref.provider = p_provider
  AND ref.provider_environment = bursar.current_provider_environment()
 WHERE ref.lookup_type = p_lookup_type AND ref.lookup_value = p_lookup_value
   AND (v_topup IS NULL OR topup.id = v_topup)
    AND (v_topup IS NOT NULL OR p_intent_id IS NOT NULL OR revision.published_at IS NOT NULL)
    AND (p_intent_id IS NULL OR (topup.catalog_revision_id = v_intent_revision
             AND topup.topup_key = v_intent_key))
  ORDER BY (revision.status = 'active') DESC, revision.revision_no DESC
  LIMIT 1;
 IF NOT FOUND AND (v_topup IS NOT NULL OR p_intent_id IS NOT NULL OR p_attempt_id IS NOT NULL)
 THEN RAISE EXCEPTION 'purchase top-up reference mismatch' USING ERRCODE='22023'; END IF;
END $$;

-- ---------------------------------------------------------------------------
-- 3. Credit operation and lease detail
-- ---------------------------------------------------------------------------

-- Reconcile an admission or charge without repricing or scanning history. The
-- durable core journal remains available when optional usage payloads are external.
CREATE FUNCTION bursar.get_operation_receipt(p_subject_id uuid, p_key text, p_kind text)
RETURNS TABLE (
    kind text, receipt_id uuid, operation text, requested numeric, charged numeric,
    allowance_amount numeric, status text, expires_at timestamptz, ledger_entry_id uuid,
    usage_charge_id uuid
)
LANGUAGE sql STABLE SET search_path TO '' AS $$
    SELECT 'charge'::text, charge.id, charge.operation, charge.requested::numeric,
           charge.charged::numeric, charge.allowance_covered::numeric,
           CASE WHEN EXISTS (
               SELECT 1 FROM bursar.usage_charge_reversals AS reversal
               WHERE reversal.tenant_id = charge.tenant_id AND reversal.charge_id = charge.id
           ) THEN 'reversed' ELSE 'recorded' END::text,
           NULL::timestamptz, charge.ledger_entry_id, charge.id
    FROM bursar.credit_usage_charges AS charge
    JOIN bursar.credit_accounts AS account ON account.id = charge.account_id
    WHERE p_kind = 'charge' AND account.subject_id = p_subject_id
      AND charge.idempotency_key = p_key
      AND bursar.is_nonempty_bounded_text(p_key, 255)
    UNION ALL
    SELECT 'lease'::text, lease.id, lease.operation,
           COALESCE(charge.requested, lease.reserved_amount, 0)::numeric,
           charge.charged::numeric, COALESCE(charge.allowance_covered, lease.reserved_allowance)::numeric,
           CASE WHEN EXISTS (
               SELECT 1 FROM bursar.usage_charge_reversals AS reversal
               WHERE reversal.tenant_id = charge.tenant_id AND reversal.charge_id = charge.id
           ) THEN 'reversed' ELSE lease.status::text END,
           lease.expires_at, charge.ledger_entry_id, lease.usage_charge_id
    FROM bursar.credit_leases AS lease
    JOIN bursar.credit_accounts AS account ON account.id = lease.account_id
    LEFT JOIN bursar.credit_usage_charges AS charge ON charge.id = lease.usage_charge_id
    WHERE p_kind = 'lease' AND account.subject_id = p_subject_id
      AND lease.idempotency_key = p_key
      AND bursar.is_nonempty_bounded_text(p_key, 255)
$$;

-- Read the immutable catalog/rate-card snapshot captured by a subject-owned lease.
CREATE FUNCTION bursar.get_credit_lease_pricing_context(
    p_subject_id uuid,
    p_lease_id uuid
)
RETURNS TABLE (
    catalog_revision_no bigint,
    plan_id uuid,
    plan_key text,
    rate_card text,
    operation text
)
LANGUAGE sql
STABLE
SET search_path TO ''
AS $$
    SELECT
        revision.revision_no,
        lease.plan_id,
        plan.plan_key,
        plan.rate_card,
        lease.operation
    FROM bursar.credit_leases AS lease
    JOIN bursar.credit_accounts AS account
      ON account.id = lease.account_id
    JOIN bursar.catalog_history AS revision
      ON revision.id = lease.catalog_revision_id
    LEFT JOIN bursar.catalog_plans AS plan
      ON plan.id = lease.plan_id
     AND plan.catalog_revision_id = lease.catalog_revision_id
    WHERE account.subject_id = p_subject_id
      AND lease.id = p_lease_id
$$;

-- ---------------------------------------------------------------------------
-- 4. Plan, allowance, and quota state
-- ---------------------------------------------------------------------------

-- Return the subject's effective plan assignment, revision pin, and transition context.
CREATE FUNCTION bursar.get_subject_plan(
    p_subject_id uuid
)
RETURNS TABLE (
    user_id uuid,
    plan_assigned_at timestamptz,
    subscription_id uuid,
    catalog_revision_pinned boolean,
    plan_id uuid,
    plan_key text,
    plan_label text,
    rate_card text,
    allowed_operations text [],
    operation_access text,
    credit_allowance_amount numeric,
    credit_allowance_priority integer,
    credit_allowance_reset_unit text,
    credit_allowance_reset_count integer,
    credit_allowance_reset_anchor text,
    credit_allowance_reset_timezone text,
    entitlements jsonb,
    credit_line numeric,
    concurrency jsonb,
    catalog_revision_no bigint
)
LANGUAGE sql
STABLE
SET search_path TO ''
AS $$
    SELECT
        account.subject_id,
        assignment.starts_at,
        assignment.subscription_id,
        assignment.catalog_revision_pinned,
        plan.id,
        plan.plan_key,
        plan.display_name,
        plan.rate_card,
        plan.allowed_operations,
        CASE
          WHEN plan.definition->'allowed_operations' = '"all"'::jsonb THEN 'all'
          WHEN jsonb_typeof(plan.definition->'allowed_operations') = 'array' THEN 'listed'
          ELSE 'none'
        END,

        plan.credit_allowance_amount,
        plan.credit_allowance_priority,
        plan.credit_allowance_reset_unit,
        plan.credit_allowance_reset_count,
        plan.credit_allowance_reset_anchor,
        plan.credit_allowance_reset_timezone,
        COALESCE(features.entitlements, '{}'::jsonb),
        plan.credit_line,
        plan.definition->'concurrency',
        revision.revision_no
    FROM bursar.account_plan_assignments AS assignment
    JOIN bursar.credit_accounts AS account
      ON account.id = assignment.account_id
    JOIN bursar.catalog_plans AS plan
      ON plan.id = assignment.plan_id
     AND plan.catalog_revision_id = assignment.catalog_revision_id
    JOIN bursar.catalog_history AS revision
      ON revision.id = plan.catalog_revision_id
    LEFT JOIN LATERAL (
        SELECT jsonb_object_agg(
            entitlement.feature_key,
            jsonb_build_object('value', entitlement.feature_value)
            ORDER BY entitlement.feature_key
        ) AS entitlements
        FROM bursar.get_subject_entitlements(
            account.subject_id,
            now()
        ) AS entitlement
    ) AS features ON true
    WHERE account.subject_id = p_subject_id
      AND assignment.starts_at <= now()
    LIMIT 1
$$;

-- Return normalized allowance consumption and reservation state for one subject window.
CREATE FUNCTION bursar.get_subject_allowance(p_subject_id uuid)
RETURNS TABLE (
    plan_id uuid,
    allowance_remaining numeric,
    allowance_total numeric,
    period_start timestamptz,
    period_end timestamptz
)
LANGUAGE sql
STABLE
SET search_path TO ''
AS $$
    WITH assigned AS (
        SELECT
            account.id AS account_id,
            assignment.plan_id,
            assignment.catalog_revision_id,
            assignment.starts_at,
            plan.credit_allowance_amount AS allowance,
            plan.credit_allowance_reset_unit AS period_unit,
            plan.credit_allowance_reset_count AS period_count,
            plan.credit_allowance_reset_anchor AS period_anchor,
            plan.credit_allowance_reset_timezone AS period_timezone
        FROM bursar.credit_accounts AS account
        JOIN bursar.account_plan_assignments AS assignment
          ON assignment.account_id = account.id
        JOIN bursar.catalog_plans AS plan
          ON plan.id = assignment.plan_id
         AND plan.catalog_revision_id = assignment.catalog_revision_id
        WHERE account.subject_id = p_subject_id
          AND assignment.starts_at <= now()
          AND plan.credit_allowance_amount IS NOT NULL
        LIMIT 1
    ),
    current_window AS (
        SELECT assigned.*, period.window_start, period.window_end
        FROM assigned
        CROSS JOIN LATERAL bursar.policy_period_window(
            assigned.starts_at,
            assigned.period_unit,
            assigned.period_count,
            assigned.period_anchor,
            assigned.period_timezone
        ) AS period
    )
    SELECT
        current_window.plan_id,
        CASE WHEN current_window.period_anchor = 'rolling' THEN
            bursar.rolling_allowance_remaining(
                current_window.account_id, current_window.starts_at,
                current_window.allowance, current_window.window_start, current_window.window_end
            )
        ELSE greatest(
            COALESCE(allowance_window.allowance, current_window.allowance)
            - COALESCE(allowance_window.consumed, 0)
            -- A read must ignore expired holds even before the next writer or sweep.
            - CASE WHEN allowance_window.reserved > 0 THEN (
                SELECT COALESCE(sum(lease.reserved_allowance), 0)
                FROM bursar.credit_leases AS lease
                WHERE lease.account_id = current_window.account_id
                  AND lease.allowance_window_id = allowance_window.id
                  AND lease.status = 'active' AND lease.expires_at > statement_timestamp()
            ) ELSE 0 END,
            0
        ) END,
        COALESCE(allowance_window.allowance, current_window.allowance),
        current_window.window_start,
        current_window.window_end
    FROM current_window
    LEFT JOIN bursar.allowance_windows AS allowance_window
      ON current_window.period_anchor <> 'rolling'
     AND allowance_window.account_id = current_window.account_id
     AND allowance_window.window_start = current_window.window_start
     AND allowance_window.window_end = current_window.window_end
    LIMIT 1
$$;

-- Return current quota consumption, reservations, remaining capacity, and overage,
-- optionally narrowed to one quota key.
CREATE FUNCTION bursar.get_subject_quota_state(
    p_subject_id uuid,
    p_quota_key text DEFAULT NULL
)
RETURNS TABLE (
    user_id uuid,
    quota_key text,
    operation_key text,
    measure_key text,
    quota_limit numeric,
    consumed numeric,
    reserved numeric,
    remaining numeric,
    overage numeric,
    enforcement text,
    window_start timestamptz,
    window_end timestamptz,
    emit_at_percent integer []
)
LANGUAGE sql
STABLE
SET search_path TO ''
AS $$
    WITH assigned AS (
        SELECT
            account.subject_id,
            account.id AS account_id,
            assignment.plan_id,
            assignment.catalog_revision_id,
            assignment.plan_key,
            assignment.starts_at
        FROM bursar.credit_accounts AS account
        JOIN bursar.account_plan_assignments AS assignment
          ON assignment.account_id = account.id
        WHERE account.subject_id = p_subject_id
          AND assignment.starts_at <= now()
        LIMIT 1
    ),
    state AS (
        SELECT
            assigned.subject_id, quota.quota_key, quota.operation_key, quota.measure_key,
            quota.quota_limit, quota.enforcement, quota.emit_at_percent,
            period.window_start, period.window_end,
            COALESCE(rolling.consumed, fixed.consumed, 0) AS consumed,
            CASE WHEN fixed.reserved > 0 THEN (
                SELECT COALESCE(sum(hold.amount), 0)
                FROM bursar.credit_leases AS lease
                JOIN bursar.credit_lease_quota_reservations AS hold ON hold.lease_id = lease.id
                WHERE lease.account_id = assigned.account_id
                  AND lease.status = 'active' AND lease.expires_at > statement_timestamp()
                  AND hold.quota_window_id = fixed.id AND hold.released_at IS NULL
            ) ELSE COALESCE(rolling.reserved, 0) END AS reserved
        FROM assigned
        JOIN bursar.catalog_plan_quotas AS quota
          ON quota.catalog_revision_id = assigned.catalog_revision_id
         AND quota.plan_key = assigned.plan_key
        CROSS JOIN LATERAL bursar.quota_policy_window(assigned.starts_at, quota.window_policy) AS period
        -- A NULL account skips the STRICT lineage query on fixed windows.
        LEFT JOIN LATERAL bursar.rolling_quota_totals(
            CASE WHEN period.is_rolling THEN assigned.account_id END,
            quota.quota_key, quota.operation_key, quota.measure_key,
            assigned.starts_at, period.window_start, period.window_end
        ) AS rolling ON true
        LEFT JOIN bursar.quota_windows AS fixed
          ON NOT period.is_rolling
         AND fixed.account_id = assigned.account_id
         AND fixed.quota_key = quota.quota_key
         AND fixed.operation_key = quota.operation_key
         AND fixed.measure_key = quota.measure_key
         AND fixed.window_start = period.window_start AND fixed.window_end = period.window_end
        WHERE p_quota_key IS NULL OR quota.quota_key = p_quota_key
    )
    SELECT
        state.subject_id,
        state.quota_key,
        state.operation_key,
        state.measure_key,
        state.quota_limit,
        state.consumed,
        state.reserved,
        greatest(
            state.quota_limit - state.consumed - state.reserved,
            0
        ),
        greatest(
            state.consumed + state.reserved - state.quota_limit,
            0
        ),
        state.enforcement,
        state.window_start,
        state.window_end,
        state.emit_at_percent
    FROM state
    ORDER BY state.quota_key
$$;

-- The notification key starts with the account. Page that account's events
-- before fetching quota details so empty and old windows need no lookup.
CREATE FUNCTION bursar.list_subject_quota_events(
    p_subject_id uuid,
    p_after timestamptz DEFAULT NULL,
    p_limit integer DEFAULT 100,
    p_idempotency_key text DEFAULT NULL,
    p_after_id uuid DEFAULT NULL
)
RETURNS TABLE (
    event_id uuid,
    quota_key text,
    operation_key text,
    measure_key text,
    event_type text,
    threshold_percent integer,
    idempotency_key text,
    usage_charge_id uuid,
    created_at timestamptz
)
LANGUAGE sql
STABLE
SET search_path TO ''
AS $$
    WITH page AS (
        SELECT event.id, event.quota_window_id, event.event_type, event.threshold_percent,
               event.idempotency_key, event.usage_charge_id, event.created_at
        FROM bursar.quota_events AS event
        JOIN bursar.credit_accounts AS account ON account.id = event.account_id
        WHERE account.subject_id = p_subject_id
          AND p_limit BETWEEN 1 AND 500
          AND (
              (p_after IS NULL AND p_after_id IS NULL)
              OR (
                  pg_catalog.isfinite(p_after) IS TRUE
                  AND (event.created_at, event.id) < (p_after, p_after_id)
              )
          )
          AND (
              p_idempotency_key IS NULL
              OR (
                  bursar.is_nonempty_bounded_text(p_idempotency_key, 255)
                  AND event.idempotency_key = p_idempotency_key
              )
          )
        ORDER BY event.created_at DESC, event.id DESC
        LIMIT p_limit
    )
    SELECT
        event.id,
        quota_window.quota_key,
        quota_window.operation_key,
        quota_window.measure_key,
        event.event_type,
        event.threshold_percent,
        event.idempotency_key,
        event.usage_charge_id,
        event.created_at
    FROM page AS event
    JOIN bursar.quota_windows AS quota_window
      ON quota_window.id = event.quota_window_id
    ORDER BY event.created_at DESC, event.id DESC
$$;

-- ---------------------------------------------------------------------------
-- 5. Checkout, subscription-change, invoice, and recharge lookups
-- ---------------------------------------------------------------------------

-- A checkout recovery needs both the original intent and its pinned catalog.
-- ID lookups avoid the catalog join. Operation keys span providers.
CREATE FUNCTION bursar.get_checkout_intent(
    p_intent_id uuid, p_subject_id uuid, p_operation_key text DEFAULT NULL
)
RETURNS TABLE (intent bursar.billing_checkout_intents, source_document jsonb)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    IF p_operation_key IS NULL THEN
        RETURN QUERY
        SELECT i, NULL::jsonb
        FROM bursar.billing_checkout_intents AS i
        WHERE i.id = p_intent_id AND i.subject_id = p_subject_id
          AND i.provider_environment = bursar.current_provider_environment();
    ELSIF p_intent_id IS NULL THEN
        RETURN QUERY
        SELECT i, revision.source_document
        FROM bursar.billing_checkout_intents AS i
        JOIN bursar.catalog_revisions AS revision ON revision.id = i.catalog_revision_id
        WHERE i.subject_id = p_subject_id AND i.operation_key = p_operation_key
          AND i.provider_environment = bursar.current_provider_environment();
    END IF;
END
$$;

-- Join the immutable terms pinned to a subscription or a change directly.
CREATE VIEW bursar.catalog_offer_context AS
SELECT
    offer.id AS offer_id,
    offer.catalog_revision_id,
    offer.offer_key,
    plan.id AS plan_id,
    offer.plan_key,
    offer.billing_unit,
    offer.billing_count,
    offer.cycle_grant_amount::numeric AS cycle_grant_amount,
    (plan.definition ->> 'rank')::integer AS plan_rank
FROM bursar.catalog_offers AS offer
LEFT JOIN bursar.catalog_plans AS plan
    ON
        offer.catalog_revision_id = plan.catalog_revision_id
        AND offer.plan_key = plan.plan_key;

-- A supplied key selects one exact transition. Without one, the partial
-- unique index identifies the subscription's only open transition.
CREATE FUNCTION bursar.find_billing_subscription_change(
    p_provider text, p_provider_subscription_id text, p_idempotency_key text DEFAULT NULL
)
RETURNS SETOF bursar.billing_subscription_changes
LANGUAGE sql STABLE SET search_path TO '' AS $$
    WITH target AS (
        SELECT id FROM bursar.subscription_details
        WHERE provider = p_provider
          AND provider_subscription_id = p_provider_subscription_id
    )
    SELECT change.*
    FROM target JOIN bursar.billing_subscription_changes AS change ON change.subscription_id = target.id
    WHERE p_idempotency_key IS NULL AND change.state IN ('awaiting_payment', 'scheduled')
    UNION ALL
    SELECT change.*
    FROM target JOIN bursar.billing_subscription_changes AS change ON change.subscription_id = target.id
    WHERE p_idempotency_key IS NOT NULL AND change.idempotency_key = p_idempotency_key
$$;

-- Test ownership without reading or exposing another subject's invoices.
CREATE FUNCTION bursar.has_billing_invoice(
    p_subject_id uuid, p_provider text, p_provider_invoice_id text
)
RETURNS boolean LANGUAGE sql STABLE SET search_path TO '' AS $$
    SELECT EXISTS (
        SELECT 1 FROM bursar.billing_invoices AS invoice
        WHERE invoice.subject_id = p_subject_id
          AND invoice.provider = p_provider
          AND invoice.provider_invoice_id = p_provider_invoice_id
    )
$$;

-- Page one subject's environment-scoped invoices by stable sort-time/ID cursor.
CREATE FUNCTION bursar.list_billing_invoices(
    p_subject_id uuid,
    p_before_sort_at timestamptz DEFAULT NULL,
    p_before_id uuid DEFAULT NULL,
    p_page_size integer DEFAULT 100
)
RETURNS TABLE (
    id uuid,
    subject_id uuid,
    provider text,
    provider_environment text,
    provider_invoice_id text,
    subscription_id uuid,
    status text,
    amount_due_minor bigint,
    amount_paid_minor bigint,
    currency text,
    period_start timestamptz,
    period_end timestamptz,
    provider_updated_at timestamptz,
    metadata jsonb,
    created_at timestamptz,
    updated_at timestamptz
)
LANGUAGE sql
STABLE
SET search_path TO ''
AS $$
    SELECT
        invoice.id,
        invoice.subject_id,
        invoice.provider,
        invoice.provider_environment,
        invoice.provider_invoice_id,
        invoice.subscription_id,
        invoice.status,
        invoice.amount_due_minor,
        invoice.amount_paid_minor,
        invoice.currency,
        invoice.period_start,
        invoice.period_end,
        invoice.provider_updated_at,
        invoice.metadata,
        invoice.created_at,
        invoice.updated_at
    FROM bursar.billing_invoices AS invoice
    WHERE invoice.subject_id = p_subject_id
      AND p_page_size BETWEEN 1 AND 500
      AND (
          (p_before_sort_at IS NULL AND p_before_id IS NULL)
          OR (
              p_before_sort_at IS NOT NULL
              AND p_before_id IS NOT NULL
              AND pg_catalog.isfinite(p_before_sort_at) IS TRUE
              AND (
                  COALESCE(invoice.period_end, invoice.created_at),
                  invoice.id
              ) < (p_before_sort_at, p_before_id)
          )
      )
    ORDER BY
        COALESCE(invoice.period_end, invoice.created_at) DESC,
        invoice.id DESC
    LIMIT p_page_size
$$;

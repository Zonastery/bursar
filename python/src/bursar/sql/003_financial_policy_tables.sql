-- Migration: 003_financial_policy_tables.sql
-- Purpose: Define immutable credit provenance, usage accounting, policy
--   windows, reservations, team attribution, and grant execution state.
-- Depends on: 002_schema_types_tables.sql.
-- Security: Makes every financial fact tenant-owned and preserves exact audit lineage.

-- Contents
--   1. Immutable ledger and lot provenance
--   2. Usage payload contracts and charges
--   3. Usage projections and transactional outbox
--   4. Plan assignments and policy windows
--   5. Quota measurements and notifications
--   6. Credit leases and quota reservations
--   7. Team accounting
--   8. Grant execution and plan migration

-- 1. Immutable ledger and lot provenance

-- Record every exact balance movement with its resulting balance, request
-- digest, and account-scoped idempotency key as the financial audit source.
-- Debt incurred is the debit magnitude less lot allocations. Debt repaid is
-- the credit less new lot contributions and restorations. Use the entry kind
-- to distinguish refund clawbacks from ordinary credit-line usage.
CREATE TABLE bursar.credit_ledger_entries (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    id uuid DEFAULT bursar.uuid_v7(),
    account_id uuid NOT NULL,
    kind bursar.ledger_entry_kind NOT NULL,
    amount bursar.credit_numeric NOT NULL
    CHECK (amount <> 0),
    balance_after bursar.credit_numeric NOT NULL,
    -- post_credit stores the original response so retries cannot mix an old
    -- balance with totals from a later operation.
    lifetime_purchased_after bursar.credit_total,
    resolved_bucket_key text CHECK (
        resolved_bucket_key IS NULL
        OR
        (amount > 0 AND bursar.is_nonempty_bounded_text(resolved_bucket_key, 255))
    ),
    reference_entry_id uuid,
    catalog_revision_id uuid,
    idempotency_key text NOT NULL
    CHECK (bursar.is_nonempty_bounded_text(idempotency_key, 255)),
    request_digest bytea NOT NULL CHECK (octet_length(request_digest) = 32),
    operation text NOT NULL
    CHECK (bursar.is_nonempty_bounded_text(operation, 255)),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (bursar.is_bounded_json_object(metadata, 16384)),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    UNIQUE (account_id, idempotency_key),
    CHECK (
        (kind IN ('grant', 'purchase', 'refund', 'release') AND amount > 0)
        OR
        (kind IN (
            'usage', 'expiry', 'revocation', 'refund_clawback', 'reservation'
        ) AND amount < 0)
        OR kind = 'adjustment'
    ),
    CHECK (reference_entry_id IS NULL OR reference_entry_id <> id),
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, id, account_id),
    FOREIGN KEY (tenant_id, account_id)
    REFERENCES bursar.credit_accounts (tenant_id, id),
    FOREIGN KEY (tenant_id, catalog_revision_id)
    REFERENCES bursar.catalog_revisions (tenant_id, id),
    FOREIGN KEY (tenant_id, reference_entry_id)
    REFERENCES bursar.credit_ledger_entries (tenant_id, id)
);

-- Track funded credit lots independently from the aggregate balance so priority,
-- expiry, consumption, provenance, and catalog-pinned policy remain reconcilable.
CREATE TABLE bursar.credit_lots (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    id uuid DEFAULT bursar.uuid_v7(),
    account_id uuid NOT NULL,
    source_entry_id uuid NOT NULL,
    catalog_revision_id uuid NOT NULL,
    bucket_key text NOT NULL,
    priority integer NOT NULL CHECK (priority >= 0),
    granted bursar.credit_numeric NOT NULL
    CHECK (granted > 0),
    consumed bursar.credit_numeric NOT NULL DEFAULT 0
    CHECK (
        consumed >= 0
        AND consumed <= granted
    ),
    expires_at timestamptz CHECK (pg_catalog.isfinite(expires_at)),
    expiry_policy_snapshot jsonb NOT NULL DEFAULT '{"type":"never"}'::jsonb
    CHECK (
        bursar.is_bounded_json_object(expiry_policy_snapshot, 32768)
        AND bursar.matches_catalog_fragment(
            expiry_policy_snapshot,
            bursar.catalog_document_shape_schema()
            -> '$defs' -> 'BucketDefinition' -> 'properties' -> 'expiry'
        )
    ),
    source_type text NOT NULL DEFAULT 'ledger'
    CHECK (source_type IN (
        'ledger', 'grant_program', 'topup', 'subscription_cycle',
        'refund', 'adjustment'
    )),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    UNIQUE (tenant_id, source_entry_id),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, account_id)
    REFERENCES bursar.credit_accounts (tenant_id, id),
    FOREIGN KEY (tenant_id, catalog_revision_id, bucket_key)
    REFERENCES bursar.catalog_buckets (tenant_id, catalog_revision_id, bucket_key),
    FOREIGN KEY (tenant_id, source_entry_id)
    REFERENCES bursar.credit_ledger_entries (tenant_id, id)
);

-- Preserve each positive ledger contribution to a lot, including merged lots,
-- so later clawbacks can identify the credits' true business origin.
CREATE TABLE bursar.credit_lot_sources (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    id uuid DEFAULT bursar.uuid_v7(),
    lot_id uuid NOT NULL,
    ledger_entry_id uuid NOT NULL,
    amount bursar.credit_numeric NOT NULL
    CHECK (amount > 0),
    source_type text NOT NULL CHECK (bursar.is_nonempty_bounded_text(source_type)),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    UNIQUE (tenant_id, ledger_entry_id),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, ledger_entry_id)
    REFERENCES bursar.credit_ledger_entries (tenant_id, id),
    FOREIGN KEY (tenant_id, lot_id)
    REFERENCES bursar.credit_lots (tenant_id, id) ON DELETE CASCADE
);

-- Attribute each debit to the lots it consumes; positive allocation amounts
-- intentionally represent the magnitude of a negative ledger movement.
CREATE TABLE bursar.credit_lot_allocations (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    -- One debit writes its allocations serially, in spend order.
    id bigint GENERATED ALWAYS AS IDENTITY,
    debit_entry_id uuid NOT NULL,
    lot_id uuid NOT NULL,
    amount bursar.credit_numeric NOT NULL
    CHECK (amount > 0),
    allocation_kind text NOT NULL
    CHECK (allocation_kind IN ('spend', 'expiry', 'revocation', 'clawback')),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    UNIQUE (tenant_id, debit_entry_id, lot_id),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, debit_entry_id)
    REFERENCES bursar.credit_ledger_entries (tenant_id, id),
    FOREIGN KEY (tenant_id, lot_id)
    REFERENCES bursar.credit_lots (tenant_id, id)
);

-- Split a lot allocation across its contributing sources so merged balances do
-- not erase provider/grant provenance during refunds or revocations.
CREATE TABLE bursar.credit_lot_source_allocations (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    id bigint GENERATED ALWAYS AS IDENTITY,
    lot_allocation_id bigint NOT NULL,
    lot_source_id uuid NOT NULL,
    amount bursar.credit_numeric NOT NULL
    CHECK (amount > 0),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    UNIQUE (tenant_id, lot_allocation_id, lot_source_id),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, lot_allocation_id)
    REFERENCES bursar.credit_lot_allocations (tenant_id, id),
    FOREIGN KEY (tenant_id, lot_source_id)
    REFERENCES bursar.credit_lot_sources (tenant_id, id)
);

-- Link refund credits back to original lot allocations, preventing restoration
-- beyond the spend that was actually attributed to that lot.
CREATE TABLE bursar.credit_lot_restorations (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    id uuid DEFAULT bursar.uuid_v7(),
    refund_entry_id uuid NOT NULL,
    original_allocation_id bigint NOT NULL,
    lot_id uuid NOT NULL,
    amount bursar.credit_numeric NOT NULL
    CHECK (amount > 0),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    UNIQUE (tenant_id, refund_entry_id, original_allocation_id),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, lot_id)
    REFERENCES bursar.credit_lots (tenant_id, id),
    FOREIGN KEY (tenant_id, original_allocation_id)
    REFERENCES bursar.credit_lot_allocations (tenant_id, id),
    FOREIGN KEY (tenant_id, refund_entry_id)
    REFERENCES bursar.credit_ledger_entries (tenant_id, id)
);

-- Restore source-level provenance alongside each lot restoration so subsequent
-- clawback and reconciliation calculations remain exact.
CREATE TABLE bursar.credit_lot_source_restorations (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    lot_restoration_id uuid NOT NULL,
    source_allocation_id bigint NOT NULL,
    amount bursar.credit_numeric NOT NULL
    CHECK (amount > 0),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    PRIMARY KEY (tenant_id, lot_restoration_id, source_allocation_id),
    FOREIGN KEY (tenant_id, lot_restoration_id)
    REFERENCES bursar.credit_lot_restorations (tenant_id, id),
    FOREIGN KEY (tenant_id, source_allocation_id)
    REFERENCES bursar.credit_lot_source_allocations (tenant_id, id)
);

-- 2. Usage payload contracts and charges

-- Check keys, scalar types and exact numeric bounds in one pass. JSON numbers
-- and decimal strings are both valid. Measures may exceed credit precision.
CREATE FUNCTION bursar.valid_measure_object(
    p_value jsonb,
    p_max_bytes integer DEFAULT 65536
)
RETURNS boolean
LANGUAGE plpgsql IMMUTABLE SET search_path TO '' AS $$
DECLARE
    v_key text;
    v_value jsonb;
    v_number numeric;
BEGIN
    p_value := COALESCE(p_value, '{}'::jsonb);
    IF NOT bursar.is_bounded_json_object(p_value, p_max_bytes) THEN
        RETURN false;
    END IF;

    FOR v_key, v_value IN SELECT * FROM jsonb_each(p_value) LOOP
        IF length(v_key) NOT BETWEEN 1 AND 255 OR jsonb_typeof(v_value) NOT IN ('number', 'string') THEN
            RETURN false;
        END IF;
        v_number := (v_value #>> '{}')::numeric;
        IF NOT bursar.is_finite_numeric(v_number) OR v_number < 0 THEN
            RETURN false;
        END IF;
    END LOOP;
    RETURN true;
EXCEPTION WHEN invalid_text_representation OR numeric_value_out_of_range THEN
    RETURN false;
END
$$;

-- Dimensions are bounded maps of scalar grouping keys.
CREATE FUNCTION bursar.valid_dimension_object(
    p_value jsonb,
    p_max_bytes integer DEFAULT 65536
)
RETURNS boolean
LANGUAGE sql IMMUTABLE PARALLEL SAFE SET search_path TO '' AS $$
    SELECT CASE WHEN bursar.is_bounded_json_object(COALESCE(p_value, '{}'::jsonb), p_max_bytes)
        THEN NOT EXISTS (
            SELECT 1 FROM jsonb_each(p_value) AS entry
            WHERE length(entry.key) NOT BETWEEN 1 AND 255
               OR jsonb_typeof(entry.value) NOT IN ('string', 'number', 'boolean')
        )
        ELSE false
    END
$$;

-- Permanently fence cancelled charge keys against late posting.
CREATE TABLE bursar.cancelled_charge_keys (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    account_id uuid NOT NULL,
    idempotency_key text NOT NULL CHECK (bursar.is_nonempty_bounded_text(idempotency_key, 255)),
    created_at timestamptz NOT NULL DEFAULT now() CHECK (pg_catalog.isfinite(created_at)),
    PRIMARY KEY (tenant_id, account_id, idempotency_key),
    FOREIGN KEY (tenant_id, account_id) REFERENCES bursar.credit_accounts (tenant_id, id)
);

-- Store the durable, low-cardinality usage charge fact with exact accounting:
-- billable usage must split fully, while record-only usage moves no credits.
CREATE TABLE bursar.credit_usage_charges (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    id uuid PRIMARY KEY DEFAULT bursar.uuid_v7(),
    account_id uuid NOT NULL,
    operation text NOT NULL
    CHECK (bursar.is_nonempty_bounded_text(operation, 255)),
    event_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(event_at)),
    requested bursar.credit_numeric NOT NULL
    CHECK (requested >= 0),
    charged bursar.credit_numeric NOT NULL
    CHECK (charged >= 0),
    allowance_requested bursar.credit_numeric NOT NULL DEFAULT 0
    CHECK (allowance_requested BETWEEN 0 AND requested),
    allowance_window_id uuid,
    allowance_covered bursar.credit_numeric NOT NULL DEFAULT 0
    CHECK (allowance_covered BETWEEN 0 AND allowance_requested),
    billing_disposition text NOT NULL DEFAULT 'billable'
    CHECK (billing_disposition IN ('billable', 'record_only')),
    catalog_revision_id uuid,
    plan_id uuid,
    rate_card_key text CHECK (
        rate_card_key IS NULL OR bursar.is_nonempty_bounded_text(rate_card_key)
    ),
    ledger_entry_id uuid,
    -- A billable receipt without a debit has no ledger balance to replay.
    zero_charge_balance bursar.credit_numeric,
    correction_of_charge_id uuid,
    idempotency_key text NOT NULL
    CHECK (bursar.is_nonempty_bounded_text(idempotency_key, 255)),
    request_digest bytea NOT NULL CHECK (octet_length(request_digest) = 32),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    UNIQUE (account_id, idempotency_key),
    CONSTRAINT credit_usage_charges_accounting_by_disposition_check
    CHECK (
        (
            billing_disposition = 'billable'
            AND charged + allowance_covered = requested
        )
        OR
        (
            billing_disposition = 'record_only'
            AND charged = 0
            AND allowance_requested = 0
            AND allowance_covered = 0
        )
    ),
    CHECK (plan_id IS NULL OR catalog_revision_id IS NOT NULL),
    CHECK (rate_card_key IS NULL OR plan_id IS NOT NULL),
    CHECK ((charged > 0) = (ledger_entry_id IS NOT NULL)),
    CHECK ((billing_disposition = 'billable' AND charged = 0) = (zero_charge_balance IS NOT NULL)),
    UNIQUE (tenant_id, id, event_at),
    UNIQUE (tenant_id, id, account_id),
    FOREIGN KEY (tenant_id, account_id)
    REFERENCES bursar.credit_accounts (tenant_id, id),
    FOREIGN KEY (tenant_id, catalog_revision_id)
    REFERENCES bursar.catalog_revisions (tenant_id, id),
    FOREIGN KEY (tenant_id, ledger_entry_id, account_id)
    REFERENCES bursar.credit_ledger_entries (tenant_id, id, account_id),
    FOREIGN KEY (tenant_id, catalog_revision_id, plan_id)
    REFERENCES bursar.catalog_plans (tenant_id, catalog_revision_id, id)
);

-- Keep high-cardinality measures, dimensions, and metadata in a time-partitioned
-- payload store whose retention can differ from the permanent financial fact.
CREATE TABLE bursar.usage_charge_payloads (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    charge_id uuid NOT NULL,
    event_at timestamptz NOT NULL
    CHECK (pg_catalog.isfinite(event_at)),
    measures jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (bursar.valid_measure_object(measures, 16384)),
    feature text CHECK (
        feature IS NULL OR bursar.is_bounded_text(feature, 255)
    ),
    model text CHECK (
        model IS NULL OR bursar.is_bounded_text(model, 255)
    ),
    region text CHECK (
        region IS NULL OR bursar.is_bounded_text(region, 255)
    ),
    dimensions jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (bursar.valid_dimension_object(dimensions, 65536)),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb
    -- Provider reconciliation receipts and other high-cardinality details are
    -- retained only here (or in ClickHouse), never in permanent ledger rows.
    CHECK (bursar.is_bounded_json_object(metadata, 1048576)),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    PRIMARY KEY (event_at, charge_id),
    FOREIGN KEY (event_at, charge_id, tenant_id)
    REFERENCES bursar.credit_usage_charges (event_at, id, tenant_id) ON DELETE CASCADE
) PARTITION BY RANGE (event_at);

-- 3. Usage projections and transactional outbox

-- Group by the dimensions the reports actually read. Operation and region
-- live on the receipt and payload. Including both here can exceed the B-tree
-- key limit with three valid 255-character UTF-8 values.
CREATE TABLE bursar.usage_daily_rollups (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    usage_day date NOT NULL CHECK (pg_catalog.isfinite(usage_day)),
    account_id uuid NOT NULL,
    model_key text NOT NULL DEFAULT ''
    CHECK (bursar.is_bounded_text(model_key, 255)),
    rollup_shard smallint NOT NULL
    CHECK (rollup_shard BETWEEN 0 AND 31),
    charged bursar.credit_total NOT NULL DEFAULT 0,
    charge_count bigint NOT NULL CHECK (charge_count > 0),
    PRIMARY KEY (usage_day, account_id, model_key, rollup_shard),
    FOREIGN KEY (tenant_id, account_id)
    REFERENCES bursar.credit_accounts (tenant_id, id)
);

-- Commit integration events in the same transaction as accounting changes;
-- lease fields make delivery retryable and tenant idempotency prevents repeats.
CREATE TABLE bursar.event_outbox (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id()
    REFERENCES bursar.tenants (id) ON DELETE RESTRICT,
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    topic text NOT NULL
    CHECK (bursar.is_nonempty_bounded_text(topic, 255)),
    aggregate_type text NOT NULL
    CHECK (bursar.is_nonempty_bounded_text(aggregate_type, 100)),
    aggregate_id uuid NOT NULL,
    idempotency_key text NOT NULL
    CHECK (bursar.is_nonempty_bounded_text(idempotency_key, 255)),
    payload_version smallint NOT NULL DEFAULT 1
    CHECK (payload_version > 0),
    payload jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (bursar.is_bounded_json_object(payload, 2097152)),
    status text NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'processing', 'delivered', 'dead_letter')),
    attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    -- Next claim time. While processing, this is the current lease deadline.
    available_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(available_at)),
    claim_token uuid,
    last_error text CHECK (
        last_error IS NULL
        OR bursar.is_nonempty_bounded_text(last_error, 8192)
    ),
    delivered_at timestamptz CHECK (pg_catalog.isfinite(delivered_at)),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    updated_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(updated_at)),
    UNIQUE (tenant_id, idempotency_key),
    CHECK ((status = 'processing') = (claim_token IS NOT NULL)),
    CHECK ((status = 'delivered') = (delivered_at IS NOT NULL))
);

-- 4. Plan assignments and policy windows

-- This is the hot current-state row. Replaced assignments are copied to the
-- append-only history table by a trigger before every update or delete.
CREATE TABLE bursar.account_plan_assignments (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    account_id uuid NOT NULL,
    PRIMARY KEY (tenant_id, account_id),
    assignment_id uuid NOT NULL DEFAULT bursar.uuid_v7() UNIQUE,
    plan_id uuid NOT NULL,
    catalog_revision_id uuid NOT NULL,
    plan_key text NOT NULL,
    catalog_revision_pinned boolean NOT NULL DEFAULT FALSE,
    source_type text NOT NULL DEFAULT 'manual'
    CHECK (source_type IN ('manual', 'subscription', 'migration', 'system')),
    source_id uuid,
    CHECK ((source_type = 'subscription') = (source_id IS NOT NULL)),
    starts_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(starts_at)),
    ends_at timestamptz CHECK (pg_catalog.isfinite(ends_at)),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    CHECK (ends_at IS NULL OR ends_at > starts_at),
    FOREIGN KEY (tenant_id, account_id)
    REFERENCES bursar.credit_accounts (tenant_id, id),
    FOREIGN KEY (tenant_id, plan_id, catalog_revision_id, plan_key)
    REFERENCES bursar.catalog_plans (tenant_id, id, catalog_revision_id, plan_key)
);

-- Preserve closed assignment intervals as effective-dated evidence, including
-- the catalog revision and replacement reason for historical policy decisions.
CREATE TABLE bursar.account_plan_assignment_history (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    assignment_id uuid NOT NULL,
    account_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    catalog_revision_id uuid NOT NULL,
    plan_key text NOT NULL,
    catalog_revision_pinned boolean NOT NULL,
    source_type text NOT NULL CHECK (source_type IN ('manual', 'subscription', 'migration', 'system')),
    source_id uuid,
    CHECK ((source_type = 'subscription') = (source_id IS NOT NULL)),
    starts_at timestamptz NOT NULL
    CHECK (pg_catalog.isfinite(starts_at)),
    ends_at timestamptz NOT NULL
    CHECK (pg_catalog.isfinite(ends_at)),
    replaced_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(replaced_at)),
    replacement_reason text NOT NULL DEFAULT 'reassigned'
    CHECK (bursar.is_nonempty_bounded_text(replacement_reason)),
    CHECK (ends_at >= starts_at),
    PRIMARY KEY (assignment_id, ends_at),
    FOREIGN KEY (tenant_id, account_id)
    REFERENCES bursar.credit_accounts (tenant_id, id),
    FOREIGN KEY (tenant_id, plan_id, catalog_revision_id, plan_key)
    REFERENCES bursar.catalog_plans (tenant_id, id, catalog_revision_id, plan_key)
);

-- Immediate transitions apply directly. Queue only future manual assignments
-- and renewal-bound catalog changes, with one effective time per request.
CREATE TABLE bursar.plan_assignment_changes (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account_id uuid NOT NULL,
    from_plan_id uuid NOT NULL,
    to_plan_id uuid NOT NULL,
    change_kind text NOT NULL DEFAULT 'manual'
    CHECK (change_kind IN ('manual', 'catalog_revision')),
    pin_overridden boolean NOT NULL DEFAULT FALSE CHECK (NOT pin_overridden OR change_kind = 'catalog_revision'),
    effective_at timestamptz NOT NULL
    CHECK (pg_catalog.isfinite(effective_at)),
    state text NOT NULL DEFAULT 'scheduled'
    CHECK (state IN ('scheduled', 'applied', 'canceled', 'failed')),
    reason text NOT NULL
    CHECK (bursar.is_nonempty_bounded_text(reason, 2048)),
    error_message text CHECK (
        error_message IS NULL
        OR bursar.is_nonempty_bounded_text(error_message, 8192)
    ),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    applied_at timestamptz CHECK (pg_catalog.isfinite(applied_at)),
    CHECK (from_plan_id <> to_plan_id),
    CHECK (
        (state = 'applied' AND applied_at IS NOT NULL)
        OR (state <> 'applied' AND applied_at IS NULL)
    ),
    FOREIGN KEY (tenant_id, account_id)
    REFERENCES bursar.credit_accounts (tenant_id, id),
    FOREIGN KEY (tenant_id, from_plan_id)
    REFERENCES bursar.catalog_plans (tenant_id, id),
    FOREIGN KEY (tenant_id, to_plan_id)
    REFERENCES bursar.catalog_plans (tenant_id, id)
);

-- Materialize exact allowance reservation/consumption for a concrete time
-- interval and catalog policy snapshot, avoiding reinterpretation after publish.
CREATE TABLE bursar.allowance_windows (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    id uuid DEFAULT bursar.uuid_v7(),
    account_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    catalog_revision_id uuid NOT NULL,
    window_start timestamptz NOT NULL
    CHECK (pg_catalog.isfinite(window_start)),
    window_end timestamptz NOT NULL
    CHECK (pg_catalog.isfinite(window_end)),
    allowance bursar.credit_numeric NOT NULL
    CHECK (allowance >= 0),
    reserved bursar.credit_numeric NOT NULL DEFAULT 0
    CHECK (reserved >= 0),
    consumed bursar.credit_numeric NOT NULL DEFAULT 0
    CHECK (consumed >= 0),
    CHECK (window_end > window_start),
    UNIQUE (
        tenant_id,
        account_id,
        plan_id,
        catalog_revision_id,
        window_start,
        window_end
    ),
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, id, account_id),
    FOREIGN KEY (tenant_id, account_id)
    REFERENCES bursar.credit_accounts (tenant_id, id),
    FOREIGN KEY (tenant_id, plan_id, catalog_revision_id)
    REFERENCES bursar.catalog_plans (tenant_id, id, catalog_revision_id)
);

ALTER TABLE bursar.credit_usage_charges
ADD FOREIGN KEY (tenant_id, allowance_window_id, account_id)
REFERENCES bursar.allowance_windows (tenant_id, id, account_id);

-- A reversal is a separate immutable fact; the original usage receipt remains intact.
CREATE TABLE bursar.usage_charge_reversals (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    id uuid PRIMARY KEY DEFAULT bursar.uuid_v7(),
    account_id uuid NOT NULL,
    charge_id uuid NOT NULL,
    idempotency_key text NOT NULL CHECK (bursar.is_nonempty_bounded_text(idempotency_key, 255)),
    request_digest bytea NOT NULL CHECK (octet_length(request_digest) = 32),
    refund_entry_id uuid,
    reason text CHECK (reason IS NULL OR bursar.is_nonempty_bounded_text(reason, 255)),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (bursar.is_bounded_json_object(metadata, 16384)),
    refunded_amount bursar.credit_numeric NOT NULL CHECK (refunded_amount >= 0),
    allowance_restored bursar.credit_numeric NOT NULL CHECK (allowance_restored >= 0),
    created_at timestamptz NOT NULL DEFAULT now() CHECK (pg_catalog.isfinite(created_at)),
    UNIQUE (tenant_id, charge_id),
    UNIQUE (tenant_id, account_id, idempotency_key),
    FOREIGN KEY (tenant_id, charge_id, account_id)
    REFERENCES bursar.credit_usage_charges (tenant_id, id, account_id),
    FOREIGN KEY (tenant_id, refund_entry_id, account_id)
    REFERENCES bursar.credit_ledger_entries (tenant_id, id, account_id)
);

-- Cache windowed quota state for admission while retaining exact limit,
-- enforcement, and revision-pinned policy used to make the decision.
CREATE TABLE bursar.quota_windows (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    id uuid DEFAULT bursar.uuid_v7(),
    account_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    catalog_revision_id uuid NOT NULL,
    quota_key text NOT NULL,
    operation_key text NOT NULL,
    measure_key text NOT NULL,
    window_start timestamptz NOT NULL
    CHECK (pg_catalog.isfinite(window_start)),
    window_end timestamptz NOT NULL
    CHECK (pg_catalog.isfinite(window_end)),
    quota_limit bursar.credit_numeric NOT NULL
    CHECK (quota_limit >= 0),
    reserved bursar.credit_numeric NOT NULL DEFAULT 0
    CHECK (reserved >= 0),
    consumed bursar.credit_numeric NOT NULL DEFAULT 0
    CHECK (consumed >= 0),
    enforcement text NOT NULL CHECK (enforcement IN ('block', 'allow')),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    CHECK (window_end > window_start),
    CONSTRAINT quota_window_identity UNIQUE (
        tenant_id,
        account_id,
        plan_id,
        catalog_revision_id,
        quota_key,
        window_start,
        window_end
    ),
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, account_id, id),
    FOREIGN KEY (tenant_id, account_id)
    REFERENCES bursar.credit_accounts (tenant_id, id),
    FOREIGN KEY (tenant_id, plan_id, catalog_revision_id)
    REFERENCES bursar.catalog_plans (tenant_id, id, catalog_revision_id)
);

-- 5. Quota measurements and notifications

-- Immutable measurements are the source of truth for rolling-window quotas
-- and corrections. quota_windows remains a materialized cache for admission.
CREATE TABLE bursar.quota_usage_events (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    id uuid DEFAULT bursar.uuid_v7(),
    account_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    catalog_revision_id uuid NOT NULL,
    catalog_quota_id uuid NOT NULL,
    quota_key text NOT NULL,
    operation_key text NOT NULL,
    measure_key text NOT NULL,
    amount bursar.credit_numeric NOT NULL
    CHECK (amount <> 0),
    event_at timestamptz NOT NULL
    CHECK (pg_catalog.isfinite(event_at)),
    usage_charge_id uuid,
    quota_window_id uuid,
    correction_of_event_id uuid,
    idempotency_key text NOT NULL
    CHECK (bursar.is_nonempty_bounded_text(idempotency_key, 255)),
    request_digest bytea NOT NULL CHECK (octet_length(request_digest) = 32),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (bursar.is_bounded_json_object(metadata, 16384)),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    UNIQUE (account_id, catalog_quota_id, idempotency_key),
    CHECK (
        correction_of_event_id IS NULL
        OR correction_of_event_id <> id
    ),
    CHECK (
        (amount > 0 AND correction_of_event_id IS NULL)
        OR (amount < 0 AND correction_of_event_id IS NOT NULL)
    ),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, account_id)
    REFERENCES bursar.credit_accounts (tenant_id, id),
    FOREIGN KEY (tenant_id, catalog_quota_id)
    REFERENCES bursar.catalog_plan_quotas (tenant_id, id),
    FOREIGN KEY (tenant_id, correction_of_event_id)
    REFERENCES bursar.quota_usage_events (tenant_id, id),
    FOREIGN KEY (tenant_id, plan_id, catalog_revision_id)
    REFERENCES bursar.catalog_plans (tenant_id, id, catalog_revision_id),
    FOREIGN KEY (tenant_id, account_id, quota_window_id)
    REFERENCES bursar.quota_windows (tenant_id, account_id, id),
    FOREIGN KEY (tenant_id, usage_charge_id, account_id)
    REFERENCES bursar.credit_usage_charges (tenant_id, id, account_id)
);

-- Deduplicate threshold and blocked notifications per quota window so retries
-- can enqueue observable events without emitting the same boundary twice.
CREATE TABLE bursar.quota_events (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    id uuid PRIMARY KEY DEFAULT bursar.uuid_v7(),
    account_id uuid NOT NULL,
    quota_window_id uuid NOT NULL,
    usage_charge_id uuid,
    event_type text NOT NULL CHECK (event_type IN ('threshold', 'blocked')),
    threshold_percent integer,
    idempotency_key text NOT NULL
    CHECK (bursar.is_nonempty_bounded_text(idempotency_key, 255)),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    -- Only blocked events have a null threshold. The account joins the
    -- window and receipt so a notification cannot mix two subjects.
    CONSTRAINT quota_event_identity UNIQUE NULLS NOT DISTINCT (
        tenant_id, account_id, quota_window_id, idempotency_key, threshold_percent
    ),
    CHECK (
        (
            event_type = 'threshold'
            AND usage_charge_id IS NOT NULL
            AND threshold_percent IS NOT NULL
            AND threshold_percent BETWEEN 1 AND 100
        )
        OR
        (event_type = 'blocked' AND usage_charge_id IS NULL AND threshold_percent IS NULL)
    ),
    FOREIGN KEY (tenant_id, account_id, quota_window_id)
    REFERENCES bursar.quota_windows (tenant_id, account_id, id),
    FOREIGN KEY (tenant_id, usage_charge_id, account_id)
    REFERENCES bursar.credit_usage_charges (tenant_id, id, account_id)
);

-- 6. Credit leases and quota reservations

-- Reserve credits and allowance before work starts, then require one complete
-- settlement receipt or a non-settled row with no terminal accounting artifacts.
CREATE TABLE bursar.credit_leases (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    id uuid DEFAULT bursar.uuid_v7(),
    account_id uuid NOT NULL,
    operation text NOT NULL
    CHECK (bursar.is_nonempty_bounded_text(operation, 255)),
    feature text CHECK (
        feature IS NULL OR bursar.is_bounded_text(feature, 255)
    ),
    measures jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (bursar.valid_measure_object(measures, 16384)),
    dimensions jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (bursar.valid_dimension_object(dimensions, 65536)),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (bursar.is_bounded_json_object(metadata, 16384)),
    catalog_revision_id uuid NOT NULL,
    plan_id uuid,
    reserved_amount bursar.credit_numeric NOT NULL
    CHECK (reserved_amount >= 0),
    reserved_allowance bursar.credit_numeric NOT NULL DEFAULT 0
    CHECK (
        reserved_allowance >= 0
        AND reserved_allowance <= reserved_amount
    ),
    allowance_window_id uuid,
    minimum_balance bursar.credit_numeric NOT NULL DEFAULT 0,
    max_concurrent integer CHECK (max_concurrent IS NULL OR max_concurrent > 0),
    expires_at timestamptz NOT NULL
    CHECK (pg_catalog.isfinite(expires_at)),
    status bursar.lease_status NOT NULL DEFAULT 'active',
    idempotency_key text NOT NULL
    CHECK (bursar.is_nonempty_bounded_text(idempotency_key, 255)),
    request_digest bytea NOT NULL CHECK (octet_length(request_digest) = 32),
    -- The linked receipt owns the settlement key, gross amount and ledger
    -- entry. Only the digest of settlement-specific input belongs here.
    settlement_request_digest bytea
    CHECK (
        settlement_request_digest IS NULL
        OR octet_length(settlement_request_digest) = 32
    ),
    usage_charge_id uuid,
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    updated_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(updated_at)),
    deferred_settlement boolean NOT NULL DEFAULT FALSE,
    UNIQUE (tenant_id, account_id, idempotency_key),
    CHECK ((status = 'settled') = (settlement_request_digest IS NOT NULL)),
    CHECK ((status = 'settled') = (usage_charge_id IS NOT NULL)),
    CHECK (plan_id IS NOT NULL OR (reserved_allowance = 0 AND allowance_window_id IS NULL)),
    CHECK (expires_at > created_at),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, account_id)
    REFERENCES bursar.credit_accounts (tenant_id, id),
    FOREIGN KEY (tenant_id, allowance_window_id, account_id)
    REFERENCES bursar.allowance_windows (tenant_id, id, account_id),
    FOREIGN KEY (tenant_id, catalog_revision_id)
    REFERENCES bursar.catalog_revisions (tenant_id, id),
    FOREIGN KEY (tenant_id, catalog_revision_id, plan_id)
    REFERENCES bursar.catalog_plans (tenant_id, catalog_revision_id, id),
    FOREIGN KEY (tenant_id, usage_charge_id, account_id)
    REFERENCES bursar.credit_usage_charges (tenant_id, id, account_id)
);

-- A lease can reserve several independently metered plan quotas. Fixed
-- reservations reference their materialized quota window. Rolling reservations
-- count until the lease expires or releases, independent of the reporting window.
CREATE TABLE bursar.credit_lease_quota_reservations (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    lease_id uuid NOT NULL,
    catalog_quota_id uuid NOT NULL,
    quota_window_id uuid,
    amount bursar.credit_numeric NOT NULL
    CHECK (amount >= 0),
    released_at timestamptz CHECK (pg_catalog.isfinite(released_at)),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    PRIMARY KEY (tenant_id, lease_id, catalog_quota_id),
    CHECK (released_at IS NULL OR released_at >= created_at),
    FOREIGN KEY (tenant_id, catalog_quota_id)
    REFERENCES bursar.catalog_plan_quotas (tenant_id, id),
    FOREIGN KEY (tenant_id, lease_id)
    REFERENCES bursar.credit_leases (tenant_id, id),
    FOREIGN KEY (tenant_id, quota_window_id)
    REFERENCES bursar.quota_windows (tenant_id, id)
);

-- 7. Team accounting

-- Give each tenant subject at most one team-owned accounting principal and make
-- creation replay-safe with a request digest and tenant idempotency key.
CREATE TABLE bursar.credit_teams (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    id uuid DEFAULT bursar.uuid_v7(),
    subject_id uuid NOT NULL,
    name text NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 200),
    creation_idempotency_key text NOT NULL
    CONSTRAINT credit_teams_creation_idempotency_key_check
    CHECK (bursar.is_nonempty_bounded_text(creation_idempotency_key, 255)),
    creation_request_digest bytea NOT NULL
    CONSTRAINT credit_teams_creation_request_digest_check
    CHECK (octet_length(creation_request_digest) = 32),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    UNIQUE (tenant_id, subject_id),
    CONSTRAINT credit_teams_creation_idempotency_key_unique
    UNIQUE (tenant_id, creation_idempotency_key),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, subject_id)
    REFERENCES bursar.subjects (tenant_id, id)
);

-- Record membership lifecycle, authorization role, and optional exact spend cap;
-- departed membership remains auditable through left_at.
CREATE TABLE bursar.credit_team_members (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    team_id uuid NOT NULL,
    subject_id uuid NOT NULL,
    role text NOT NULL CHECK (role IN ('owner', 'admin', 'member')),
    spend_cap bursar.credit_numeric
    CHECK (
        spend_cap IS NULL
        OR spend_cap >= 0
    ),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    left_at timestamptz CHECK (pg_catalog.isfinite(left_at)),
    PRIMARY KEY (tenant_id, team_id, subject_id),
    CHECK (left_at IS NULL OR left_at >= created_at),
    FOREIGN KEY (tenant_id, subject_id)
    REFERENCES bursar.subjects (tenant_id, id),
    FOREIGN KEY (tenant_id, team_id)
    REFERENCES bursar.credit_teams (tenant_id, id) ON DELETE CASCADE
);

-- Team usage is attributed to the member that initiated it. This keeps the
-- monetary ledger account-centric while making member spend caps auditable
-- and atomically enforceable.
CREATE TABLE bursar.credit_team_usage_charges (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    team_id uuid NOT NULL,
    subject_id uuid NOT NULL,
    ledger_entry_id uuid,
    operation text NOT NULL CHECK (bursar.is_nonempty_bounded_text(operation)),
    amount bursar.credit_numeric NOT NULL
    CHECK (amount >= 0),
    balance_after bursar.credit_numeric NOT NULL,
    CHECK ((amount = 0) = (ledger_entry_id IS NULL)),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (bursar.is_bounded_json_object(metadata, 16384)),
    idempotency_key text NOT NULL
    CHECK (bursar.is_nonempty_bounded_text(idempotency_key, 255)),
    request_digest bytea NOT NULL CHECK (octet_length(request_digest) = 32),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    PRIMARY KEY (tenant_id, team_id, idempotency_key),
    FOREIGN KEY (tenant_id, ledger_entry_id)
    REFERENCES bursar.credit_ledger_entries (tenant_id, id),
    FOREIGN KEY (tenant_id, team_id, subject_id)
    REFERENCES bursar.credit_team_members (tenant_id, team_id, subject_id)
);

-- 8. Grant execution and plan migration

-- Capture a qualifying program event against its catalog projection while
-- deduplicating on the stable program key across catalog revisions.
CREATE TABLE bursar.grant_program_events (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    id uuid PRIMARY KEY DEFAULT bursar.uuid_v7(),
    catalog_revision_id uuid NOT NULL,
    grant_program_id uuid NOT NULL,
    program_key text NOT NULL CHECK (bursar.is_nonempty_bounded_text(program_key)),
    subject_id uuid NOT NULL,
    event_key text NOT NULL CHECK (bursar.is_nonempty_bounded_text(event_key)),
    idempotency_scope text NOT NULL
    CHECK (idempotency_scope IN ('subject', 'event')),
    referrer_subject_id uuid,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (bursar.is_bounded_json_object(metadata, 16384)),
    occurred_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(occurred_at)),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    -- Program keys are stable business identities across catalog revisions.
    -- This prevents a catalog publish from accidentally re-awarding a
    -- lifetime promotion whose projection received a new UUID.
    UNIQUE (tenant_id, program_key, subject_id, event_key),
    UNIQUE (tenant_id, id, grant_program_id),
    FOREIGN KEY (tenant_id, grant_program_id, catalog_revision_id)
    REFERENCES bursar.catalog_grant_programs (tenant_id, id, catalog_revision_id),
    FOREIGN KEY (tenant_id, referrer_subject_id)
    REFERENCES bursar.subjects (tenant_id, id),
    FOREIGN KEY (tenant_id, subject_id)
    REFERENCES bursar.subjects (tenant_id, id)
);

CREATE UNIQUE INDEX grant_program_events_subject_scope_unique
ON bursar.grant_program_events (tenant_id, program_key, subject_id)
WHERE idempotency_scope = 'subject';

-- Prove each configured award executed once for an event and link the resulting
-- positive ledger entry to its award. Both references must identify the same
-- revision-specific program, even when two programs share a catalog.
CREATE TABLE bursar.grant_award_executions (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    grant_event_id uuid NOT NULL,
    catalog_grant_award_id uuid NOT NULL,
    grant_program_id uuid NOT NULL,
    recipient_subject_id uuid NOT NULL,
    ledger_entry_id uuid NOT NULL,
    granted_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(granted_at)),
    PRIMARY KEY (tenant_id, grant_event_id, grant_program_id, catalog_grant_award_id),
    UNIQUE (tenant_id, ledger_entry_id),
    FOREIGN KEY (tenant_id, catalog_grant_award_id, grant_program_id)
    REFERENCES bursar.catalog_grant_awards (tenant_id, id, grant_program_id),
    FOREIGN KEY (tenant_id, grant_event_id, grant_program_id)
    REFERENCES bursar.grant_program_events (tenant_id, id, grant_program_id),
    FOREIGN KEY (tenant_id, ledger_entry_id)
    REFERENCES bursar.credit_ledger_entries (tenant_id, id),
    FOREIGN KEY (tenant_id, recipient_subject_id)
    REFERENCES bursar.subjects (tenant_id, id)
);

-- Track resumable bulk plan rollout by cursor and terminal state so operators
-- can continue after failure without reprocessing already migrated accounts.
CREATE TABLE bursar.credit_plan_migrations (
    tenant_id uuid NOT NULL DEFAULT bursar.require_tenant_id(),
    id uuid PRIMARY KEY DEFAULT bursar.uuid_v7(),
    from_plan_id uuid,
    to_plan_id uuid NOT NULL,
    cursor_account_id uuid,
    migrated_count integer NOT NULL DEFAULT 0 CHECK (migrated_count >= 0),
    status text NOT NULL DEFAULT 'running'
    CHECK (status IN ('running', 'completed')),
    created_at timestamptz NOT NULL DEFAULT now()
    CHECK (pg_catalog.isfinite(created_at)),
    CHECK (from_plan_id IS NULL OR from_plan_id <> to_plan_id),
    FOREIGN KEY (tenant_id, from_plan_id)
    REFERENCES bursar.catalog_plans (tenant_id, id),
    FOREIGN KEY (tenant_id, to_plan_id)
    REFERENCES bursar.catalog_plans (tenant_id, id)
);

-- Compact proof that a billable receipt has already contributed to a daily
-- rollup. Payload expiry and backend cutovers must not count it twice.
CREATE TABLE bursar.usage_rollup_contributions (
    tenant_id uuid NOT NULL,
    charge_id uuid NOT NULL,
    event_at timestamptz NOT NULL CHECK (pg_catalog.isfinite(event_at)),
    -- The same key supports exact receipt lookups and global expiry batches.
    PRIMARY KEY (event_at, tenant_id, charge_id),
    FOREIGN KEY (event_at, tenant_id, charge_id)
    REFERENCES bursar.credit_usage_charges (event_at, tenant_id, id)
);

-- Ephemeral, tenant-scoped verification receipts for an in-progress cutover.
-- Detailed usage remains in the source/destination, not in this work table.
CREATE TABLE bursar.usage_backend_cutover_items (
    tenant_id uuid NOT NULL,
    charge_id uuid NOT NULL,
    event_at timestamptz NOT NULL CHECK (pg_catalog.isfinite(event_at)),
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (tenant_id, charge_id, event_at),
    FOREIGN KEY (tenant_id, charge_id, event_at)
    REFERENCES bursar.credit_usage_charges (tenant_id, id, event_at)
);

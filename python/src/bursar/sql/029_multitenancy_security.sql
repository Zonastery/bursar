-- Migration: 029_multitenancy_security.sql
-- Purpose: Install tenant lifecycle RPCs, forced RLS, and the SDK allow-list.
-- Depends on: Role setup in 026 and the complete storage RPC surface in 028.
-- Security: Revoke implicit function access before any caller gets schema USAGE.
--   Migration 030 assigns the final owners before the baseline commits.

-- 1. Operator-only tenant lifecycle

-- Provision or replay one global tenant slug without permitting ID reassignment.
CREATE FUNCTION bursar.create_tenant(
    p_tenant_id uuid,
    p_slug text,
    p_display_name text,
    p_provider_environment text
)
RETURNS uuid
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $$
DECLARE
    v_id uuid;
BEGIN
    IF p_provider_environment IS NULL OR p_provider_environment NOT IN ('live', 'test', 'sandbox')
       OR NOT bursar.is_bounded_text(p_slug, 100)
       OR lower(btrim(p_slug))
          !~ '^[a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?$'
       OR (
           p_display_name IS NOT NULL
           AND NOT bursar.is_bounded_text(p_display_name, 255)
       )
    THEN
        RAISE EXCEPTION 'invalid tenant'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO bursar.tenants AS existing(id, slug, display_name, provider_environment)
    VALUES (
        COALESCE(p_tenant_id, bursar.uuid_v7()),
        lower(btrim(p_slug)),
        p_display_name,
        p_provider_environment
    )
    ON CONFLICT (slug) DO UPDATE
    SET display_name = EXCLUDED.display_name
    WHERE (p_tenant_id IS NULL OR existing.id = EXCLUDED.id)
      AND existing.provider_environment = EXCLUDED.provider_environment
    RETURNING id INTO v_id;

    IF v_id IS NULL THEN
        RAISE EXCEPTION 'tenant slug is already assigned to another id or provider environment'
            USING ERRCODE = '23505';
    END IF;

    RETURN v_id;
END
$$;

-- Cross-tenant deployment workers resolve an active tenant without requiring
-- any ambient tenant context, including before the host bootstraps a tenant.
CREATE FUNCTION bursar.get_tenant_context_by_slug(p_slug text)
RETURNS TABLE (tenant_id uuid, provider_environment text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT id, tenants.provider_environment FROM bursar.tenants
    WHERE slug = lower(btrim(p_slug)) AND status = 'active'
$$;
COMMENT ON FUNCTION bursar.get_tenant_context_by_slug(text) IS
'Resolves an active tenant and its provider environment for operator workers.';

-- Apply one allow-listed tenant lifecycle status by exact tenant identity.
CREATE FUNCTION bursar.set_tenant_status(
    p_tenant_id uuid,
    p_status text
)
RETURNS boolean
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $$
    UPDATE bursar.tenants
    SET status = p_status
    WHERE id = p_tenant_id
      AND p_status IN ('active', 'suspended', 'closed')
    RETURNING true
$$;

-- 2. Shared helper privileges

-- PostgreSQL grants PUBLIC function execution by default. At this point the
-- migration principal still owns every function, including the storage RPCs.
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA bursar
FROM PUBLIC, bursar_client, bursar_operator;
REVOKE ALL ON SCHEMA bursar FROM bursar_client, bursar_operator;
-- Include views created in 028 and any grants inherited from host defaults.
REVOKE ALL ON ALL TABLES IN SCHEMA bursar FROM PUBLIC, bursar_client, bursar_operator;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA bursar FROM bursar_client, bursar_operator;

GRANT USAGE ON SCHEMA bursar TO bursar_runtime, bursar_operator_runtime, bursar_client, bursar_operator;
GRANT USAGE ON SCHEMA extensions TO bursar_runtime, bursar_operator_runtime;
GRANT EXECUTE ON FUNCTION extensions.jsonb_matches_schema(json, jsonb)
TO bursar_runtime, bursar_operator_runtime;
GRANT EXECUTE ON FUNCTION
extensions.jsonschema_is_valid(json),
extensions.jsonschema_validation_errors(json, json)
TO bursar_runtime;

-- Cross-tenant work needs only these checks, exports, and outbox helpers.
-- The partition owner needs no tenant or billing functions.
GRANT EXECUTE ON FUNCTION
bursar.catalog_document_shape_schema(),
bursar.matches_catalog_definitions(jsonb, text[]),
bursar.policy_duration_seconds(jsonb),
bursar.current_tenant_id(),
bursar.usage_charge_export_json(bursar.credit_usage_charges, uuid, bursar.usage_charge_payloads, boolean),
bursar.usage_pricing_snapshot(bursar.credit_usage_charges),
bursar.digest_numeric_text(numeric),
bursar.is_bounded_json_object(jsonb, integer),
bursar.is_bounded_text(text, integer),
bursar.is_nonempty_bounded_text(text, integer),
bursar.is_finite_numeric(numeric),
bursar.is_credit_numeric(numeric),
bursar.valid_dimension_object(jsonb, integer),
bursar.valid_measure_object(jsonb, integer),
bursar.uuid_v7()
TO bursar_operator_runtime;

-- 3. Tenant access

-- Use the raw UUID only on the registry. The validated lookup used by all
-- other policies reads this table to check status and provider environment.
GRANT SELECT (id, slug, status, provider_environment, usage_backend, usage_cutover_target)
ON bursar.tenants TO bursar_runtime;
ALTER TABLE bursar.tenants FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_self_read ON bursar.tenants
FOR SELECT TO bursar_runtime
USING (id = (SELECT bursar.current_tenant_id()));

-- Quota validators need the global retention and event-lateness settings.
GRANT SELECT (
    singleton, quota_event_retention_days, quota_correction_window_days,
    quota_retention_safety_days, quota_max_lateness_seconds
) ON bursar.storage_settings TO bursar_runtime;

-- All storage readers see the same singleton, with different column grants.
CREATE POLICY storage_settings_read ON bursar.storage_settings
FOR SELECT TO bursar_runtime, bursar_operator_runtime, bursar_partition_runtime USING (TRUE);

-- Readable SDK fields. Keep receipt internals, webhook leases, checkout
-- links, usage payloads and reconciliation state behind the relevant RPCs.
GRANT SELECT (id, subject_id, account_kind, balance, lifetime_purchased)
ON bursar.credit_accounts TO bursar_client;
GRANT SELECT (account_id, bucket_key, granted, consumed, expires_at)
ON bursar.credit_lots TO bursar_client;
GRANT SELECT (
    id, account_id, operation, catalog_revision_id, plan_id, reserved_amount, reserved_allowance,
    expires_at, status, idempotency_key, usage_charge_id, allowance_window_id
) ON bursar.credit_leases TO bursar_client;
GRANT SELECT (
    id, account_id, amount, kind, operation, reference_entry_id, idempotency_key, metadata, created_at
) ON bursar.credit_ledger_entries TO bursar_client;
GRANT SELECT (
    tenant_id, id, account_id, operation, event_at, requested, charged, allowance_covered, catalog_revision_id,
    plan_id, ledger_entry_id, idempotency_key
) ON bursar.credit_usage_charges TO bursar_client;
GRANT SELECT (tenant_id, charge_id) ON bursar.usage_charge_reversals TO bursar_client;
GRANT SELECT (id, subject_id, name) ON bursar.credit_teams TO bursar_client;
GRANT SELECT (team_id, subject_id, role, spend_cap, left_at, created_at)
ON bursar.credit_team_members TO bursar_client;
GRANT SELECT (team_id, subject_id, amount) ON bursar.credit_team_usage_charges TO bursar_client;

GRANT SELECT (
    account_id, catalog_revision_id, plan_id, plan_key, starts_at, ends_at,
    source_type, source_id, catalog_revision_pinned
) ON bursar.account_plan_assignments TO bursar_client;
GRANT SELECT (catalog_revision_id, bucket_key, priority, expiry_policy) ON bursar.catalog_buckets TO bursar_client;
GRANT SELECT (
    id, catalog_revision_id, plan_key, display_name, rate_card, allowed_operations, definition,
    credit_allowance_amount, credit_allowance_priority, credit_allowance_reset_unit, credit_allowance_reset_count,
    credit_allowance_reset_anchor, credit_allowance_reset_timezone, credit_policy_key, admission_policy_key
) ON bursar.catalog_plans TO bursar_client;
GRANT SELECT (catalog_revision_id, policy_key, policy_type, credit_limit)
ON bursar.catalog_credit_policies TO bursar_client;
GRANT SELECT (catalog_revision_id, policy_key, max_in_flight, definition)
ON bursar.catalog_admission_policies TO bursar_client;
GRANT SELECT (catalog_revision_id, feature_key, value_type, default_value)
ON bursar.catalog_entitlement_features TO bursar_client;
GRANT SELECT (catalog_revision_id, plan_key, feature_key, feature_value)
ON bursar.catalog_plan_features TO bursar_client;
GRANT SELECT (id, account_id, plan_id, catalog_revision_id, window_start, window_end, consumed, reserved)
ON bursar.allowance_windows TO bursar_client;
GRANT SELECT (
    id, account_id, plan_id, catalog_revision_id, quota_key, operation_key, measure_key,
    window_start, window_end, consumed, reserved
) ON bursar.quota_windows TO bursar_client;
GRANT SELECT (
    id, account_id, quota_window_id, event_type, threshold_percent, idempotency_key, usage_charge_id, created_at
) ON bursar.quota_events TO bursar_client;
GRANT SELECT (account_id, plan_id, catalog_revision_id, quota_key, operation_key, measure_key, event_at, amount)
ON bursar.quota_usage_events TO bursar_client;
GRANT SELECT (lease_id, catalog_quota_id, quota_window_id, amount, released_at, created_at)
ON bursar.credit_lease_quota_reservations TO bursar_client;
GRANT SELECT (
    id, catalog_revision_id, plan_key, quota_key, operation_key, measure_key,
    quota_limit, window_policy, enforcement, emit_at_percent
) ON bursar.catalog_plan_quotas TO bursar_client;

GRANT SELECT (subject_id, provider, provider_customer_id, email) ON bursar.billing_customers TO bursar_client;
GRANT SELECT (subject_id, auto_recharge, overage_protection, email_notifications, usage_alerts, invoice_reminders)
ON bursar.billing_preferences TO bursar_client;
GRANT SELECT (
    id, subject_id, provider, provider_payment_id, provider_invoice_id, amount_minor,
    tax_minor, currency, purpose, status, provider_updated_at, metadata
) ON bursar.billing_payments TO bursar_client;
GRANT SELECT (
    id, subject_id, provider, provider_environment, provider_invoice_id, subscription_id, status,
    amount_due_minor, amount_paid_minor, currency, period_start, period_end, provider_updated_at,
    metadata, created_at, updated_at
) ON bursar.billing_invoices TO bursar_client;
GRANT SELECT (
    tenant_id, subject_id, enabled, armed, state, provider, catalog_revision_id,
    topup_id, quantity, threshold, updated_at
) ON bursar.billing_auto_recharge_profiles TO bursar_client;
GRANT SELECT (subject_id, state, created_at) ON bursar.billing_auto_recharge_attempts TO bursar_client;
GRANT SELECT (tenant_id, id, catalog_revision_id, topup_key) ON bursar.catalog_topups TO bursar_client;
GRANT SELECT (tenant_id, catalog_revision_id, max_purchases, period_unit, period_count, period_anchor, period_timezone)
ON bursar.catalog_auto_recharge_policies TO bursar_client;

-- A plan migration request is a single constrained insert. The server
-- chooses the tenant, job ID and initial progress. Only the worker advances it.
GRANT SELECT (id), INSERT (from_plan_id, to_plan_id) ON bursar.credit_plan_migrations TO bursar_client;

-- Identity columns allocate their own keys without direct sequence grants.
-- FOR ALL uses the same predicate for USING and WITH CHECK. The scalar
-- subquery lets PostgreSQL check the tenant outside the per-row scan.
-- 026 enabled RLS on all tables. The partition owner secures individual
-- children through secure_tenant_partition in 030 and during maintenance.
DO $$
DECLARE
    v_table name;
    v_table_oid oid;
    v_roles text;
    v_scope text;
BEGIN
    FOR v_table, v_table_oid IN
        SELECT relation.relname, relation.oid
        FROM pg_class AS relation
        JOIN pg_attribute AS attribute ON attribute.attrelid = relation.oid
        WHERE relation.relnamespace = 'bursar'::regnamespace
          AND relation.relkind IN ('r', 'p')
          AND NOT relation.relispartition
          AND attribute.attname = 'tenant_id'
          AND NOT attribute.attisdropped
    LOOP
        EXECUTE format('ALTER TABLE bursar.%I FORCE ROW LEVEL SECURITY', v_table);
        -- Only operator RPCs can verify a backend migration or clear its receipts.
        CONTINUE WHEN v_table = 'usage_backend_cutover_items';

        -- Rollup markers are written with ON CONFLICT DO NOTHING. Only
        -- the retention job reads or deletes them.
        IF v_table = 'usage_rollup_contributions' THEN
            GRANT INSERT ON bursar.usage_rollup_contributions TO bursar_runtime;
            CREATE POLICY tenant_isolation ON bursar.usage_rollup_contributions
            FOR INSERT TO bursar_runtime WITH CHECK (tenant_id = (SELECT bursar.require_tenant_id()));
            CONTINUE;
        END IF;
        EXECUTE format('GRANT SELECT, INSERT ON TABLE bursar.%I TO bursar_runtime', v_table);
        -- The caller shares the runtime's row predicate only on tables
        -- with explicit read grants. Column privileges also restrict inserts.
        v_roles := 'bursar_runtime';
        IF has_any_column_privilege('bursar_client', v_table_oid, 'SELECT') THEN
            v_roles := 'bursar_runtime, bursar_client';
        END IF;

        -- require_tenant_id validates both settings against the registry.
        -- Catalog bindings can contain several environments in one document.
        v_scope := 'tenant_id = (SELECT bursar.require_tenant_id())';
        IF v_table IN (
            'billing_subscriptions', 'billing_customers', 'billing_payments', 'billing_invoices',
            'billing_auto_recharge_profiles', 'billing_auto_recharge_attempts'
        ) THEN
            v_scope := v_scope || ' AND provider_environment = '
                || '(SELECT pg_catalog.current_setting(''bursar.provider_environment'', TRUE))';
        END IF;
        EXECUTE format('CREATE POLICY tenant_isolation ON bursar.%I TO %s USING (%s)', v_table, v_roles, v_scope);
    END LOOP;
END
$$;

-- Subscription changes inherit their provider environment from the subscription.
GRANT SELECT (
    tenant_id, id, subscription_id, state, from_offer_id, from_catalog_revision_id, to_offer_id,
    to_catalog_revision_id, effective_at, effective_behavior, proration_behavior, provider_operation_id,
    idempotency_key, region, error_message, created_at, updated_at, quote_fingerprint
) ON bursar.billing_subscription_changes TO bursar_client;
CREATE POLICY client_subscription_change ON bursar.billing_subscription_changes FOR SELECT TO bursar_client
USING (
    tenant_id = (SELECT bursar.require_tenant_id())
    AND EXISTS (
        SELECT FROM bursar.subscription_details AS subscription
        WHERE subscription.id = billing_subscription_changes.subscription_id
    )
);

-- Allow only the columns changed by tenant RPCs. Never grant table-wide
-- UPDATE: a column REVOKE cannot override it. Catalog projections, grant
-- receipts and other insert-only facts receive no write path after insert.
GRANT UPDATE (pseudonymized_at) ON bursar.subjects TO bursar_runtime;
GRANT UPDATE (status, retired_at) ON bursar.catalog_revisions TO bursar_runtime;
GRANT UPDATE (deactivated_at) ON bursar.catalog_activation_history TO bursar_runtime;

GRANT UPDATE (balance, lifetime_purchased, signup_receipt, version) ON bursar.credit_accounts TO bursar_runtime;
GRANT UPDATE (consumed, expires_at, expiry_policy_snapshot, granted, source_type)
ON bursar.credit_lots TO bursar_runtime;
GRANT UPDATE (source_type) ON bursar.credit_lot_sources TO bursar_runtime;
GRANT UPDATE (creation_idempotency_key) ON bursar.credit_teams TO bursar_runtime;
GRANT UPDATE (left_at, role, spend_cap) ON bursar.credit_team_members TO bursar_runtime;
GRANT UPDATE (cursor_account_id, migrated_count, status) ON bursar.credit_plan_migrations TO bursar_runtime;
GRANT UPDATE (
    catalog_revision_id, catalog_revision_pinned, ends_at, plan_id, plan_key, source_id, source_type, starts_at
) ON bursar.account_plan_assignments TO bursar_runtime;
-- Queue entries store one effective time for both manual and renewal changes.
GRANT UPDATE (
    applied_at, effective_at, error_message, from_plan_id, pin_overridden, reason, state, to_plan_id
) ON bursar.plan_assignment_changes TO bursar_runtime;
GRANT UPDATE (allowance, catalog_revision_id, consumed, plan_id, reserved)
ON bursar.allowance_windows TO bursar_runtime;
GRANT UPDATE (
    catalog_revision_id, consumed, enforcement, measure_key, operation_key, plan_id, quota_limit, reserved
) ON bursar.quota_windows TO bursar_runtime;
GRANT UPDATE (expires_at, settlement_request_digest, status, usage_charge_id)
ON bursar.credit_leases TO bursar_runtime;
GRANT UPDATE (released_at) ON bursar.credit_lease_quota_reservations TO bursar_runtime;
GRANT UPDATE (charge_count, charged) ON bursar.usage_daily_rollups TO bursar_runtime;

-- PostgreSQL requires UPDATE on one column for SELECT ... FOR UPDATE/SHARE.
-- The internal mutation guard still rejects direct edits to these facts.
GRANT UPDATE (id) ON
bursar.credit_ledger_entries,
bursar.credit_lot_allocations,
bursar.credit_lot_source_allocations,
bursar.credit_lot_restorations,
bursar.credit_usage_charges,
bursar.quota_usage_events
TO bursar_runtime;

GRANT UPDATE (email, metadata, provider_customer_id) ON bursar.billing_customers TO bursar_runtime;
GRANT UPDATE (
    cancel_at, cancel_at_period_end, catalog_revision_id, current_period_end, current_period_start, ended_at,
    entitlement_billing_event_id, entitlement_deselected_at, entitlement_provider_updated_at,
    entitlement_reconciliation_outcome, entitlement_selected_at, grace_ends_at, grace_expired_at,
    metadata, offer_id, provider_customer_id, provider_updated_at, status, status_changed_at, trial_end
) ON bursar.billing_subscriptions TO bursar_runtime;
GRANT UPDATE (
    metadata, provider_invoice_id, provider_updated_at, status, status_changed_at, tax_minor, topup_id
) ON bursar.billing_payments TO bursar_runtime;
GRANT UPDATE (
    attempt_count, claim_expires_at, claim_token, completed_at, last_error, resolved_topup_id, status, subject_id
) ON bursar.billing_events TO bursar_runtime;
GRANT UPDATE (envelope) ON bursar.billing_event_payloads TO bursar_runtime;
GRANT UPDATE (payload) ON bursar.event_outbox TO bursar_runtime;
GRANT UPDATE (metadata) ON bursar.billing_subscription_conflicts TO bursar_runtime;
GRANT UPDATE (metadata, provider_updated_at, reason, status) ON bursar.billing_refunds, bursar.billing_disputes
TO bursar_runtime;
GRANT UPDATE (ledger_entry_id) ON bursar.billing_refund_grants TO bursar_runtime;
GRANT UPDATE (error_message, provider_operation_id, state) ON bursar.billing_subscription_changes TO bursar_runtime;
GRANT UPDATE (
    armed, catalog_revision_id, consecutive_failures, last_attempt_at, max_consecutive_failures,
    provider, quantity, rearm_above, state, threshold, topup_id
) ON bursar.billing_auto_recharge_profiles TO bursar_runtime;
GRANT UPDATE (failure_code, failure_message, metadata, provider_attempt_id, state)
ON bursar.billing_auto_recharge_attempts TO bursar_runtime;
GRANT UPDATE (checkout_url, dispatch_started_at, provider_customer_id, provider_session_id, status)
ON bursar.billing_checkout_intents TO bursar_runtime;
GRANT UPDATE (
    amount_due_minor, amount_paid_minor, metadata, period_end, period_start,
    provider_updated_at, status, subscription_id
) ON bursar.billing_invoices TO bursar_runtime;
GRANT UPDATE (auto_recharge, email_notifications, invoice_reminders, overage_protection, usage_alerts)
ON bursar.billing_preferences TO bursar_runtime;

-- Only unassignment and temporary team, subject or lot cleanup delete
-- tenant rows. Expiry and retention deletes belong to the operator.
GRANT DELETE ON TABLE
bursar.account_plan_assignments,
bursar.credit_lots,
bursar.credit_teams,
bursar.subjects
TO bursar_runtime;

-- 4. Tenant reads, client RPCs and host trigger integration

-- Views use the same forced policies as tenant RPCs. Their callers can
-- validate the bound context without access to the tenant registry.
GRANT EXECUTE ON FUNCTION
bursar.bind_tenant_context(uuid, text),
bursar.current_tenant_id(),
bursar.require_tenant_id(),
bursar.current_provider_environment()
TO bursar_client, bursar_operator;
GRANT SELECT ON bursar.bound_tenant TO bursar_client, bursar_operator;
GRANT SELECT ON bursar.catalog_history, bursar.catalog_offer_context, bursar.subscription_details TO bursar_client;
GRANT SELECT ON bursar.outbox_stats TO bursar_operator;

-- Keyset pagination needs the cursor and LIMIT on the indexed table scan.
-- Even a query without SDK predicates can only read this tenant's dead letters.
CREATE POLICY operator_dead_letters ON bursar.event_outbox
FOR SELECT TO bursar_operator
USING (tenant_id = (SELECT bursar.require_tenant_id()) AND status = 'dead_letter');
GRANT SELECT (
    tenant_id, id, topic, aggregate_type, aggregate_id, payload_version,
    status, attempt_count, last_error, created_at, updated_at
) ON bursar.event_outbox TO bursar_operator;

-- Keep the client surface explicit and signature-qualified.
GRANT EXECUTE ON FUNCTION
bursar.uuid_v7(),
bursar.tenant_slug_matches(text),
bursar.is_nonempty_bounded_text(text, integer),
bursar.is_valid_timezone(text),
bursar.policy_period_window(timestamptz, text, integer, text, text, timestamptz),
bursar.quota_policy_window(timestamptz, jsonb, timestamptz),
bursar.rolling_allowance_remaining(uuid, uuid, uuid, numeric, timestamptz, timestamptz, uuid),
bursar.rolling_quota_totals(uuid, text, text, text, text, timestamptz, timestamptz, timestamptz),
bursar.auto_recharge_policy_window(uuid, text, integer, text, text),
bursar.usage_analytics_slice(timestamptz, timestamptz),
bursar.publish_and_activate_catalog(integer, jsonb, text, boolean, jsonb),
bursar.activate_catalog_revision(bigint, jsonb),
bursar.active_catalog_revision(),
bursar.execute_grant_program(text, text, uuid, text, uuid, text, jsonb),
bursar.provision_subject_account(uuid, text, text, jsonb),
bursar.post_credit(uuid, bursar.ledger_entry_kind, numeric, text, text, jsonb, text, uuid, timestamptz, numeric),
bursar.post_usage(uuid, text, numeric, text, text, text, text, text, jsonb, jsonb, jsonb, uuid, bigint),
bursar.refund_credit_by_entry(uuid, numeric, text, text, jsonb),
bursar.reverse_usage_charge(uuid, uuid, text, text, jsonb),
bursar.revoke_subject_credits_by_operation(uuid, text),
bursar.deduct_team(uuid, uuid, numeric, text, text, jsonb, uuid, bigint),
bursar.create_team(uuid, text, text, numeric),
bursar.change_team_member(uuid, uuid, text, text, numeric),
bursar.list_team_members(uuid),
bursar.get_team_balance(uuid),
bursar.create_lease_for_operation(
    uuid, text, numeric, text, interval, jsonb, text, jsonb, jsonb, numeric, integer, uuid, bigint
),
bursar.settle_lease(uuid, uuid, numeric, text, text, text, text, jsonb, jsonb, jsonb),
bursar.change_lease(uuid, uuid, text, interval),
bursar.sweep_expired_lots(integer, uuid, boolean),
bursar.expire_leases(integer),
bursar.claim_billing_event(text, text, text, jsonb, integer, integer),
bursar.finish_billing_event(text, text, uuid, bursar.billing_event_status, text),
bursar.record_subscription_conflict(uuid, text, text, text, text, jsonb),
bursar.pseudonymize_financial_subject(uuid),
bursar.claim_auto_recharge_attempt(uuid, text, text, integer, text),
bursar.advance_auto_recharge_attempt(uuid, bursar.recharge_attempt_status, text, text, text, jsonb, text, text, text),
bursar.upsert_billing_customer(uuid, text, text, text),
bursar.upsert_billing_subscription(
    uuid, text, text, text, uuid, bursar.billing_subscription_status, timestamptz, timestamptz, boolean, jsonb,
    timestamptz, timestamptz, timestamptz, timestamptz, timestamptz, uuid, text
),
bursar.upsert_billing_payment(
    uuid, text, text, bigint, bigint, text, text, bursar.billing_payment_status, timestamptz, text, jsonb, uuid,
    uuid
),
bursar.grant_billing_credit(uuid, uuid, uuid, numeric, integer, uuid),
bursar.upsert_billing_refund(text, text, text, bigint, text, text, timestamptz, uuid, text, jsonb),
bursar.upsert_auto_recharge_profile(
    uuid, boolean, text, uuid, integer, numeric, integer, text, integer, text, text, boolean, text
),
bursar.resume_auto_recharge_profile(uuid, text, uuid, integer, numeric),
bursar.get_auto_recharge_operational_window(uuid),
bursar.upsert_billing_preferences(uuid, boolean, boolean, boolean, boolean, boolean),
bursar.observe_billing_invoice_outcome(text, text, text),
bursar.has_billing_invoice(uuid, text, text),
bursar.upsert_billing_invoice(
    uuid, text, text, uuid, text, bigint, bigint, text, timestamptz, timestamptz, jsonb, timestamptz
),
bursar.upsert_billing_dispute(text, text, uuid, text, text, jsonb, timestamptz),
bursar.create_checkout_intent(uuid, text, text, text, text, bytea, timestamptz, text, uuid, uuid, text),
bursar.advance_checkout_intent(uuid, text, text, text, text, uuid),
bursar.claim_checkout_dispatch(uuid),
bursar.checkout_session_matches(uuid, uuid, text, text),
bursar.check_usage_backend(text),
bursar.set_subject_plan(uuid, text, timestamptz),
bursar.unassign_plan(uuid, text),
bursar.reconcile_subscription_entitlement(
    uuid, uuid, uuid, bursar.billing_subscription_status, timestamptz, timestamptz, boolean, text
),
bursar.expire_subscription_grace_period(uuid, uuid, timestamptz, timestamptz),
bursar.set_plan_revision_pin(uuid, boolean),
bursar.start_plan_migration(uuid, uuid),
bursar.migrate_plan_batch(uuid, integer),
bursar.open_subscription_change(uuid, uuid, timestamptz, text, text, text, text, text),
bursar.advance_subscription_change(bigint, text, text, text),
bursar.apply_due_plan_assignment_changes(integer),
bursar.get_credit_bucket_balances(uuid),
bursar.get_credit_state(uuid),
bursar.get_operation_receipt(uuid, text, text),
bursar.get_credit_lease_pricing_context(uuid, uuid),
bursar.get_subject_plan(uuid),
bursar.get_subject_allowance(uuid, timestamptz),
bursar.get_subject_entitlements(uuid, timestamptz),
bursar.get_subject_quota_state(uuid, text),
bursar.list_subject_quota_events(uuid, timestamptz, integer, text, uuid),
bursar.get_billing_customer(uuid, text, text),
bursar.list_billing_subscriptions(uuid, text, text),
bursar.list_expired_grace_subscriptions(timestamptz, integer),
bursar.get_billing_payment_by_provider(text, text),
bursar.get_auto_recharge_profile(uuid),
bursar.count_auto_recharge_attempts(uuid, timestamptz),
bursar.resolve_catalog_offer(text, text, text, uuid, uuid),
bursar.resolve_catalog_topup(text, text, text, uuid, text, uuid, uuid, uuid),
bursar.get_checkout_intent(uuid, uuid, text),
bursar.find_billing_subscription_change(text, text, text),
bursar.list_billing_invoices(uuid, timestamptz, uuid, integer),
bursar.list_ledger(uuid, timestamptz, uuid, integer, text[], timestamptz, timestamptz, boolean),
bursar.list_usage_charges(uuid, timestamptz, uuid, integer, timestamptz, timestamptz, boolean),
bursar.list_usage_charges_by_reference(uuid, text, text[]),
bursar.cancel_missing_charge(uuid, text),
bursar.get_ledger_entry(uuid, uuid),
bursar.spend_by_user(timestamptz, timestamptz, integer),
bursar.spend_by_model(timestamptz, timestamptz),
bursar.daily_spend(timestamptz, timestamptz),
bursar.aggregate_usage_stats(timestamptz, timestamptz)
TO bursar_client;

-- The runtime-owned signup hook resolves exactly one active tenant slug
-- through the operator-owned helper before provisioning under tenant RLS.
GRANT EXECUTE ON FUNCTION bursar.resolve_active_tenant_for_trigger(text) TO bursar_runtime;

-- 5. Security catalog comments

COMMENT ON TABLE bursar.tenants IS
'SaaS tenant boundary for all Bursar catalog, credit, billing, and usage data.';

COMMENT ON FUNCTION bursar.current_tenant_id() IS
'Returns the tenant UUID explicitly bound to the current transaction.';

COMMENT ON FUNCTION bursar.require_tenant_id() IS
'Validates the active tenant and provider environment and returns the transaction tenant UUID.';

COMMENT ON FUNCTION bursar.create_tenant(uuid, text, text, text) IS
'Operator-only idempotent tenant provisioning RPC.';

COMMENT ON FUNCTION bursar.set_tenant_status(uuid, text) IS
'Operator-only tenant activation, suspension, and closure RPC.';

-- Migration: 028_operator_runtime_role.sql
-- Purpose: Assign operator, partition, and tenant functions to dedicated owners.
-- Depends on: 027_multitenancy_security.sql plus payload partitions and pg_partman.
-- Security: Non-login owners receive separate DDL, cross-tenant, or tenant access.
--   The migration principal retains no SECURITY DEFINER RPCs.

-- 1. Operator access

-- Grants limit commands and columns. Only the listed relations have
-- cross-tenant policies. Keep tenant predicates separate so their indexes
-- remain usable without a role-dependent OR on every read.
-- Lot accounting helpers remain tenant-scoped and receive no operator grant.
GRANT SELECT (window_policy) ON bursar.catalog_plan_quotas TO bursar_operator_runtime;
GRANT SELECT (tenant_id, id, subject_id) ON bursar.credit_accounts TO bursar_operator_runtime;
CREATE POLICY operator_read ON bursar.catalog_plan_quotas FOR SELECT TO bursar_operator_runtime USING (TRUE);
CREATE POLICY operator_read ON bursar.credit_accounts FOR SELECT TO bursar_operator_runtime USING (TRUE);

-- All three owners use the shared storage_settings read policy in 027.
GRANT SELECT, UPDATE ON bursar.storage_settings TO bursar_operator_runtime;
CREATE POLICY operator_configure ON bursar.storage_settings FOR UPDATE TO bursar_operator_runtime USING (TRUE);

GRANT SELECT (
    id, slug, display_name, provider_environment, status, usage_backend, usage_cutover_target, usage_cutover_cutoff
),
INSERT, UPDATE (display_name, status, usage_backend, usage_cutover_target, usage_cutover_cutoff)
ON bursar.tenants TO bursar_operator_runtime;
GRANT SELECT (
    id, tenant_id, subject_id, provider, provider_environment, provider_event_id, event_type, status, completed_at,
    payload_received_at, payload_archived_at, payload_object_key, payload_object_version
), UPDATE (payload_archived_at, payload_object_key, payload_object_version)
ON bursar.billing_events TO bursar_operator_runtime;
GRANT SELECT (tenant_id, id, status, updated_at, dimensions, metadata), UPDATE (dimensions, metadata)
ON bursar.credit_leases TO bursar_operator_runtime;
GRANT SELECT, DELETE, UPDATE (
    attempt_count, available_at, claim_token, delivered_at, last_error, status
) ON bursar.event_outbox TO bursar_operator_runtime;
GRANT SELECT, INSERT, DELETE ON bursar.usage_backend_cutover_items TO bursar_operator_runtime;
GRANT SELECT, INSERT, DELETE, UPDATE (charge_count, charged)
ON bursar.usage_daily_rollups TO bursar_operator_runtime;

CREATE POLICY operator_access ON bursar.tenants TO bursar_operator_runtime USING (TRUE);
CREATE POLICY operator_access ON bursar.billing_events TO bursar_operator_runtime USING (TRUE);
CREATE POLICY operator_access ON bursar.credit_leases TO bursar_operator_runtime USING (TRUE);
CREATE POLICY operator_access ON bursar.event_outbox TO bursar_operator_runtime USING (TRUE);
CREATE POLICY operator_access ON bursar.usage_backend_cutover_items TO bursar_operator_runtime USING (TRUE);
CREATE POLICY operator_access ON bursar.usage_daily_rollups TO bursar_operator_runtime USING (TRUE);

-- FOR UPDATE SKIP LOCKED needs UPDATE on one column even when the job
-- only deletes expired rows. WITH CHECK (FALSE) rejects actual rewrites.
GRANT SELECT (tenant_id, event_id, received_at, envelope), UPDATE (event_id), DELETE
ON bursar.billing_event_payloads TO bursar_operator_runtime;
GRANT SELECT (id, created_at), UPDATE (id), DELETE ON bursar.quota_events TO bursar_operator_runtime;
GRANT SELECT (tenant_id, id, event_at, correction_of_event_id), UPDATE (id), DELETE
ON bursar.quota_usage_events TO bursar_operator_runtime;
GRANT SELECT, INSERT, UPDATE (id), DELETE ON bursar.credit_usage_charges TO bursar_operator_runtime;
GRANT SELECT, INSERT, UPDATE (charge_id), DELETE
ON bursar.usage_charge_payloads, bursar.usage_rollup_contributions TO bursar_operator_runtime;

DO $$
DECLARE
    v_table text;
BEGIN
    FOREACH v_table IN ARRAY ARRAY[
        'billing_event_payloads', 'quota_events', 'quota_usage_events',
        'usage_charge_payloads'
    ] LOOP
        EXECUTE format(
            'CREATE POLICY operator_retention ON bursar.%I TO bursar_operator_runtime '
            'USING (TRUE) WITH CHECK (FALSE)', v_table
        );
    END LOOP;
END
$$;

DO $$
DECLARE
    v_table text;
BEGIN
    FOREACH v_table IN ARRAY ARRAY['credit_usage_charges', 'usage_rollup_contributions'] LOOP
        EXECUTE format('CREATE POLICY operator_retention_select ON bursar.%I FOR SELECT TO bursar_operator_runtime USING (TRUE)', v_table);
        EXECUTE format('CREATE POLICY operator_retention_delete ON bursar.%I FOR DELETE TO bursar_operator_runtime USING (TRUE)', v_table);
        EXECUTE format('CREATE POLICY operator_retention_update ON bursar.%I FOR UPDATE TO bursar_operator_runtime USING (TRUE) WITH CHECK (FALSE)', v_table);
    END LOOP;
END
$$;

-- Only usage imports and their rollup markers may insert into retention tables.
CREATE POLICY operator_import ON bursar.credit_usage_charges FOR INSERT TO bursar_operator_runtime WITH CHECK (TRUE);
CREATE POLICY operator_import ON bursar.usage_charge_payloads FOR INSERT TO bursar_operator_runtime WITH CHECK (TRUE);
CREATE POLICY operator_import ON bursar.usage_rollup_contributions
FOR INSERT TO bursar_operator_runtime WITH CHECK (TRUE);

-- 2. Private partition owner

-- pg_partman is SECURITY INVOKER. Its private definer owns Bursar's payload
-- partitions, templates, and maintenance helpers, can maintain pg_partman
-- configuration, and can read the global retention policy.
-- The role is NOLOGIN; only the trusted migration principal gets SET membership.
GRANT USAGE, CREATE ON SCHEMA bursar
TO bursar_partition_runtime;
GRANT USAGE ON SCHEMA partman
TO bursar_partition_runtime;
-- ATTACH PARTITION clones the parent's row trigger onto each usage child.
GRANT EXECUTE ON FUNCTION bursar.project_usage_charge() TO bursar_partition_runtime;
GRANT SELECT (singleton, usage_payload_retention_days, billing_payload_retention_days, maintenance_lock_timeout_ms)
ON bursar.storage_settings TO bursar_partition_runtime;
GRANT SELECT (usage_cutover_target, usage_cutover_cutoff) ON TABLE bursar.tenants
TO bursar_partition_runtime;
GRANT SELECT, UPDATE, DELETE ON TABLE partman.part_config
TO bursar_partition_runtime;
GRANT SELECT, UPDATE, DELETE ON TABLE partman.part_config_sub
TO bursar_partition_runtime;
-- pg_partman's invoker routines call one another. Grant its installed
-- routines without exposing unrelated host functions in the same schema.
DO $$
DECLARE
    v_routines text;
BEGIN
    SELECT string_agg(d.objid::regprocedure::text, ', ')
    INTO v_routines
    FROM pg_depend AS d
    JOIN pg_extension AS e ON e.oid = d.refobjid
    WHERE d.classid = 'pg_proc'::regclass AND d.refclassid = 'pg_extension'::regclass
      AND d.deptype = 'e' AND e.extname = 'pg_partman';
    EXECUTE 'GRANT EXECUTE ON ROUTINE ' || v_routines || ' TO bursar_partition_runtime';
END
$$;

-- pg_partman verifies template ownership before creating each future child.
-- CREATE is needed only for this ownership transfer, not at runtime.
GRANT CREATE ON SCHEMA partman
TO bursar_partition_runtime;
ALTER TABLE partman.template_bursar_usage_charge_payloads
OWNER TO bursar_partition_runtime;
ALTER TABLE partman.template_bursar_billing_event_payloads
OWNER TO bursar_partition_runtime;
REVOKE CREATE ON SCHEMA partman
FROM bursar_partition_runtime;

-- Partition retirement must not remove source data during a cutover.
CREATE POLICY partition_runtime_read_tenant_cutovers
ON bursar.tenants FOR SELECT TO bursar_partition_runtime USING (TRUE);

-- Transfer both partitioned parents and every existing child to the private DDL
-- owner so future pg_partman maintenance does not inherit migration-login authority.
ALTER TABLE bursar.usage_charge_payloads
OWNER TO bursar_partition_runtime;
ALTER TABLE bursar.billing_event_payloads
OWNER TO bursar_partition_runtime;

DO $$
DECLARE
    v_partition regclass;
BEGIN
    FOR v_partition IN
        SELECT inhrelid::regclass FROM pg_inherits
        WHERE inhparent IN (
            'bursar.usage_charge_payloads'::regclass,
            'bursar.billing_event_payloads'::regclass
        )
    LOOP
        EXECUTE format('ALTER TABLE %s OWNER TO bursar_partition_runtime', v_partition);
    END LOOP;
END
$$;

-- Apply the same policy to existing children as to future partitions.
ALTER FUNCTION bursar.secure_tenant_partition(regclass) OWNER TO bursar_partition_runtime;
SET LOCAL ROLE bursar_partition_runtime;
SELECT bursar.secure_tenant_partition(inhrelid)
FROM pg_inherits
WHERE inhparent IN (
    'bursar.usage_charge_payloads'::regclass,
    'bursar.billing_event_payloads'::regclass
);
RESET ROLE;

-- 3. Operator RPC ownership

-- This RPC validates and locks the requested parent before calling
-- pg_partman. Only this maintenance entry point needs partition ownership.
GRANT EXECUTE ON FUNCTION bursar.run_storage_partition_maintenance(text, timestamptz)
TO bursar_operator, bursar_operator_runtime;
ALTER FUNCTION bursar.run_storage_partition_maintenance(text, timestamptz) OWNER TO bursar_partition_runtime;

-- These signatures belong exclusively to the operator. The caller has
-- EXECUTE without membership in the owner role.
GRANT CREATE ON SCHEMA bursar TO bursar_operator_runtime;

DO $$
DECLARE
    v_function text;
    v_operator_functions constant text[] := ARRAY[
        'bursar.verify_usage_cutover_item(uuid,uuid,timestamptz,text)',
        'bursar.finish_usage_backend_cutover(uuid,text,bigint)',
        'bursar.import_usage_cutover_item(uuid,jsonb)',
        'bursar.list_usage_cutover_postgres(uuid,timestamptz,uuid,integer)',
        'bursar.begin_usage_backend_cutover(uuid,text,timestamptz)',
        'bursar.abort_usage_backend_cutover(uuid)',
        'bursar.configure_storage(integer,integer,integer,integer,integer,integer,integer,integer,integer,integer,integer,integer,integer,integer)',
        'bursar.claim_outbox_events(integer,integer,text[],uuid)',
        'bursar.claim_tenant_outbox_events(uuid,integer,integer,text[])',
        'bursar.export_usage_charge(uuid)',
        'bursar.export_billing_event_payload(uuid)',
        'bursar.complete_outbox_event(bigint,uuid,uuid)',
        'bursar.archive_billing_event_payload(uuid,text,text)',
        'bursar.fail_outbox_event(bigint,uuid,text,integer,integer,uuid)',
        'bursar.run_storage_maintenance(timestamptz,boolean)',
        'bursar.run_maintenance(integer)',
        'bursar.create_tenant(uuid,text,text,text)',
        'bursar.get_tenant_context_by_slug(text)',
        'bursar.set_tenant_status(uuid,text)',
        'bursar.resolve_active_tenant_for_trigger(text)',
        'bursar.renew_tenant_outbox_claim(uuid,bigint,uuid,integer)',
        'bursar.complete_tenant_outbox_event(uuid,bigint,uuid)',
        'bursar.fail_tenant_outbox_event(uuid,bigint,uuid,text,integer,integer)',
        'bursar.require_outbox_tenant(uuid)',
        'bursar.requeue_outbox_dead_letter(uuid,bigint)'
    ];
BEGIN
    FOREACH v_function IN ARRAY v_operator_functions LOOP
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION %s TO bursar_operator',
            v_function
        );
        EXECUTE format(
            'ALTER FUNCTION %s OWNER TO bursar_operator_runtime',
            v_function
        );
    END LOOP;
END
$$;

REVOKE CREATE ON SCHEMA bursar FROM bursar_operator_runtime;

-- 4. Tenant view and RPC ownership

-- The private partition routines and exact operator signatures already
-- have their final owners. Private invoker helpers, including recharge failure
-- accounting, retain their owner.
GRANT CREATE ON SCHEMA bursar TO bursar_runtime;
ALTER VIEW bursar.bound_tenant OWNER TO bursar_runtime;
ALTER VIEW bursar.catalog_history OWNER TO bursar_runtime;
ALTER VIEW bursar.catalog_offer_context OWNER TO bursar_runtime;
ALTER VIEW bursar.subscription_details OWNER TO bursar_runtime;
ALTER VIEW bursar.outbox_stats OWNER TO bursar_runtime;
DO $$
DECLARE
    v_function regprocedure;
BEGIN
    FOR v_function IN
        SELECT oid::regprocedure FROM pg_proc
        WHERE pronamespace = 'bursar'::regnamespace
          AND (prosecdef OR has_function_privilege('bursar_client', oid, 'EXECUTE'))
          AND proowner = current_user::regrole
    LOOP
        EXECUTE format('ALTER FUNCTION %s OWNER TO bursar_runtime', v_function);
    END LOOP;
END
$$;
REVOKE CREATE ON SCHEMA bursar FROM bursar_runtime;

SET LOCAL ROLE bursar_runtime;
GRANT EXECUTE ON FUNCTION bursar.run_tenant_maintenance(integer) TO bursar_operator_runtime;
RESET ROLE;

-- The migration login has SET-only membership in the owner role. Grant the
-- host integration functions explicitly, including the signup trigger hook.
SET LOCAL ROLE bursar_runtime;
DO $$
DECLARE
    v_function text;
BEGIN
    FOREACH v_function IN ARRAY ARRAY[
        'bursar.provision_subject_account_on_insert()',
        'bursar.settle_job(text,uuid,text)',
        'bursar.release_job(text,uuid,text)',
        'bursar.get_subject_feature(text,uuid,text)'
    ] LOOP
        EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO %I', v_function, session_user);
    END LOOP;
END
$$;
RESET ROLE;

COMMENT ON ROLE bursar_operator_runtime IS
'NOLOGIN owner for forced-RLS cross-tenant Bursar operator RPCs.';

COMMENT ON ROLE bursar_partition_runtime IS
'NOLOGIN owner for Bursar pg_partman maintenance and payload partitions.';

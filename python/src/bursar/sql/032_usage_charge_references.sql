-- Migration: 032_usage_charge_references.sql
-- Purpose: Read retained billable usage by caller-supplied references without paging account history.
-- Depends on: Usage payload partitions and tenant roles installed by migrations 001 through 030.
-- Security: Only bursar_client can call the runtime-owned RPC under forced tenant RLS.

-- A reference may be much longer than a B-tree key. Keep the index bounded
-- and recheck the complete reference IDs after looking up candidate rows.
SET LOCAL ROLE bursar_partition_runtime;
CREATE INDEX usage_payload_reference_idx ON bursar.usage_charge_payloads (
    tenant_id,
    pg_catalog.hashtext(COALESCE(metadata ->> 'referenceId', metadata ->> 'reference_id'))
)
WHERE COALESCE(metadata ->> 'referenceId', metadata ->> 'reference_id') IS NOT NULL;
RESET ROLE;

GRANT CREATE ON SCHEMA bursar TO bursar_runtime;
SET LOCAL ROLE bursar_runtime;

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
    allowance_requested numeric,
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
        charge.allowance_requested::numeric,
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

REVOKE ALL ON FUNCTION bursar.list_usage_charges_by_reference(uuid, text, text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION bursar.list_usage_charges_by_reference(uuid, text, text[]) TO bursar_client;
COMMENT ON FUNCTION bursar.list_usage_charges_by_reference(uuid, text, text[])
IS 'Return retained billable charges for one tenant subject and exact reference type and IDs, newest first.';

RESET ROLE;
REVOKE CREATE ON SCHEMA bursar FROM bursar_runtime;

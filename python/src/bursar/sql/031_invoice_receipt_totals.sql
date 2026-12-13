-- Migration: 031_invoice_receipt_totals.sql
-- Purpose: Normalize historical Dodo receipt totals across SDKs.
-- Depends on: 024_query_rpc.sql and 029_multitenancy_security.sql.
-- Security: Preserve the existing tenant-scoped invoker and payment RPC boundaries.

GRANT CREATE ON SCHEMA bursar TO bursar_runtime;
SET LOCAL ROLE bursar_runtime;

CREATE OR REPLACE FUNCTION bursar.list_billing_invoices(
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
        CASE WHEN payment.subject_id = invoice.subject_id
                  AND payment.provider_invoice_id = invoice.provider_invoice_id
                  AND payment.currency = invoice.currency AND payment.purpose = 'subscription'
                  AND invoice.status = 'paid' AND payment.amount_minor = invoice.amount_due_minor
                  AND payment.tax_minor <= 9007199254740991 - invoice.amount_due_minor
             THEN invoice.amount_due_minor + payment.tax_minor ELSE invoice.amount_due_minor END,
        CASE WHEN payment.subject_id = invoice.subject_id
                  AND payment.provider_invoice_id = invoice.provider_invoice_id
                  AND payment.currency = invoice.currency AND payment.purpose = 'subscription'
                  AND invoice.status = 'paid' AND payment.amount_minor = invoice.amount_paid_minor
                  AND payment.tax_minor <= 9007199254740991 - invoice.amount_paid_minor
             THEN invoice.amount_paid_minor + payment.tax_minor ELSE invoice.amount_paid_minor END,
        invoice.currency,
        invoice.period_start,
        invoice.period_end,
        invoice.provider_updated_at,
        invoice.metadata,
        invoice.created_at,
        invoice.updated_at
    FROM bursar.billing_invoices AS invoice
    LEFT JOIN LATERAL bursar.get_billing_payment_by_provider(
        invoice.provider, invoice.provider_invoice_id
    ) AS payment ON invoice.provider = 'dodo'
        AND payment.provider_payment_id = invoice.provider_invoice_id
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

RESET ROLE;
REVOKE CREATE ON SCHEMA bursar FROM bursar_runtime;

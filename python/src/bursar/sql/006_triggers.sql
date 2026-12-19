-- Migration: 006_triggers.sql
-- Purpose: Attach lifecycle, accounting, projection, outbox, timestamp, and
--   refund invariant functions to their owning tables.
-- Depends on: 005_constraints.sql.
-- Security: Makes protected mutation paths and cross-row guards unavoidable.

-- Tenant ownership and insert-only rows are protected by RLS and column
-- grants in 029 and 030. These hooks serve independent business rules.
DO $$
DECLARE
    v_table text;
BEGIN
    FOREACH v_table IN ARRAY ARRAY[
        'billing_auto_recharge_attempts', 'billing_auto_recharge_profiles',
        'billing_checkout_intents', 'billing_invoices', 'billing_subscription_changes',
        'credit_leases', 'event_outbox'
    ] LOOP
        EXECUTE format(
            'CREATE TRIGGER touch_updated_at BEFORE UPDATE ON bursar.%I '
            'FOR EACH ROW EXECUTE FUNCTION bursar.touch_updated_at()',
            v_table
        );
    END LOOP;

    -- Some accounting rows require UPDATE privilege solely for row locks.
    -- Real mutations must originate inside an accounting or retention path.
    FOREACH v_table IN ARRAY ARRAY[
        'credit_ledger_entries', 'credit_lots', 'credit_lot_sources',
        'credit_lot_allocations', 'credit_lot_source_allocations',
        'credit_lot_restorations', 'credit_usage_charges', 'usage_charge_reversals', 'quota_usage_events'
    ] LOOP
        EXECUTE format(
            'CREATE TRIGGER internal_mutation BEFORE %sUPDATE OR DELETE ON bursar.%I '
            'FOR EACH ROW EXECUTE FUNCTION bursar.require_internal_mutation()',
            CASE WHEN v_table = 'credit_ledger_entries' THEN 'INSERT OR ' ELSE '' END,
            v_table
        );
    END LOOP;
END
$$;

-- Catalog lifecycle and typed projection validation
CREATE TRIGGER catalog_revision_state
BEFORE UPDATE OR DELETE ON bursar.catalog_revisions
FOR EACH ROW EXECUTE FUNCTION bursar.one_active_catalog_revision();

CREATE TRIGGER catalog_admission_operations_validate
AFTER INSERT ON bursar.catalog_admission_policies
REFERENCING NEW TABLE AS inserted
FOR EACH STATEMENT EXECUTE FUNCTION bursar.validate_catalog_pricing_references();

CREATE TRIGGER catalog_plan_pricing_validate
AFTER INSERT ON bursar.catalog_plans
REFERENCING NEW TABLE AS inserted
FOR EACH STATEMENT EXECUTE FUNCTION bursar.validate_catalog_pricing_references();

CREATE TRIGGER catalog_plan_feature_validate
BEFORE INSERT ON bursar.catalog_plan_features
FOR EACH ROW EXECUTE FUNCTION bursar.validate_catalog_plan_feature();

CREATE TRIGGER catalog_plan_quota_measure_validate
AFTER INSERT ON bursar.catalog_plan_quotas
REFERENCING NEW TABLE AS inserted
FOR EACH STATEMENT EXECUTE FUNCTION bursar.validate_catalog_pricing_references();

CREATE TRIGGER catalog_grant_award_validate
BEFORE INSERT ON bursar.catalog_grant_awards
FOR EACH ROW WHEN (NEW.recipient = 'referrer')
EXECUTE FUNCTION bursar.validate_catalog_grant_award();

CREATE TRIGGER catalog_auto_recharge_policy_validate
BEFORE INSERT ON bursar.catalog_auto_recharge_policies
FOR EACH ROW
EXECUTE FUNCTION bursar.validate_catalog_auto_recharge_policy();

CREATE TRIGGER catalog_provider_ref_validate
BEFORE INSERT ON bursar.catalog_provider_refs
FOR EACH ROW EXECUTE FUNCTION bursar.validate_catalog_provider_ref();

-- Ledger and lot provenance

-- Protect the financial ledger and lot provenance as internally authored
-- accounting state; insert guards serialize and cap every provenance edge.
CREATE TRIGGER ledger_balance_invariant
BEFORE INSERT ON bursar.credit_ledger_entries
FOR EACH ROW EXECUTE FUNCTION bursar.check_ledger_balance();

CREATE TRIGGER lot_source_invariant
BEFORE INSERT ON bursar.credit_lots
FOR EACH ROW EXECUTE FUNCTION bursar.check_credit_lot();

CREATE TRIGGER lot_funding_source_invariant
BEFORE INSERT ON bursar.credit_lot_sources
FOR EACH ROW EXECUTE FUNCTION bursar.check_credit_lot_source();

CREATE TRIGGER lot_allocation_invariant
BEFORE INSERT ON bursar.credit_lot_allocations
FOR EACH ROW EXECUTE FUNCTION bursar.check_lot_allocation();

CREATE TRIGGER lot_source_allocation_invariant
BEFORE INSERT ON bursar.credit_lot_source_allocations
FOR EACH ROW EXECUTE FUNCTION bursar.check_lot_source_allocation();

CREATE TRIGGER lot_restoration_invariant
BEFORE INSERT ON bursar.credit_lot_restorations
FOR EACH ROW EXECUTE FUNCTION bursar.check_lot_restoration();

CREATE TRIGGER lot_source_restoration_invariant
BEFORE INSERT ON bursar.credit_lot_source_restorations
FOR EACH ROW EXECUTE FUNCTION bursar.check_lot_source_restoration();

-- Usage, quota, and grant facts

-- Keep durable usage facts immutable and project payload-backed PostgreSQL usage
-- after its dimensional payload row is inserted in the same transaction.
CREATE TRIGGER usage_charge_projection
AFTER INSERT ON bursar.usage_charge_payloads
FOR EACH ROW EXECUTE FUNCTION bursar.project_usage_charge();

-- Validate immutable quota measurements before insert, then publish both
-- measurements and notification boundaries through the transactional outbox.
CREATE TRIGGER quota_usage_event_invariant
BEFORE INSERT ON bursar.quota_usage_events
FOR EACH ROW EXECUTE FUNCTION bursar.check_quota_usage_event();

CREATE TRIGGER quota_usage_event_outbox
AFTER INSERT ON bursar.quota_usage_events
FOR EACH ROW EXECUTE FUNCTION bursar.enqueue_quota_measurement();

CREATE TRIGGER quota_notification_outbox
AFTER INSERT ON bursar.quota_events
FOR EACH ROW EXECUTE FUNCTION bursar.enqueue_quota_notification();

-- Mutable operational lifecycle

CREATE TRIGGER account_rearm_auto_recharge
AFTER UPDATE OF balance ON bursar.credit_accounts
FOR EACH ROW WHEN (NEW.account_kind = 'personal' AND NEW.balance > OLD.balance)
EXECUTE FUNCTION bursar.rearm_auto_recharge_profile();

CREATE TRIGGER plan_assignment_archive
BEFORE UPDATE OR DELETE ON bursar.account_plan_assignments
FOR EACH ROW EXECUTE FUNCTION bursar.archive_plan_assignment();

-- Payment and webhook status hooks additionally reject invalid provider state
-- regressions and enqueue each newly completed PostgreSQL-backed webhook once.
CREATE TRIGGER billing_payment_status_transition
BEFORE UPDATE OF status, amount_minor, tax_minor ON bursar.billing_payments
FOR EACH ROW EXECUTE FUNCTION bursar.validate_billing_payment_transition();

CREATE TRIGGER billing_event_completed_outbox
AFTER UPDATE OF status ON bursar.billing_events
FOR EACH ROW WHEN (
    NEW.status IN ('completed', 'ignored') AND OLD.status IS DISTINCT FROM NEW.status
)
EXECUTE FUNCTION bursar.enqueue_completed_billing_event();

-- Terminal provider outcomes permit idempotent same-state updates.
CREATE TRIGGER billing_refund_status_transition
BEFORE UPDATE OF status ON bursar.billing_refunds
FOR EACH ROW EXECUTE FUNCTION bursar.validate_billing_refund_transition();

-- Refund accounting bounds

-- Pending already reserves the full amount. The transition guard prevents
-- failed/canceled rows from ever reserving funds again.
CREATE TRIGGER refund_bounds
AFTER INSERT OR UPDATE OF amount_minor, payment_id, provider, provider_environment, currency
ON bursar.billing_refunds
FOR EACH ROW EXECUTE FUNCTION bursar.check_refund_bounds();

CREATE TRIGGER refund_grant_bounds
BEFORE INSERT OR UPDATE ON bursar.billing_refund_grants
FOR EACH ROW EXECUTE FUNCTION bursar.allocate_refund_credits();

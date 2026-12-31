-- Migration: 007_indexes.sql
-- Purpose: Add business uniqueness, query-path, worker, retention, foreign-key,
--   and tenant-leading indexes across catalog, accounting, and billing tables.
-- Depends on: 006_triggers.sql.
-- Security: Keeps tenant filters indexable and enforces singleton active states.

-- Contents
--   1. Catalog activation and resolution
--   2. Ledger, lots, usage, and outbox
--   3. Plan, quota, and lease operations
--   4. Team, grant, and migration lookups
--   5. Billing lifecycle and worker lookups
--   6. Referencing-side foreign-key support

-- 1. Catalog activation and resolution

-- Enforce one active revision, open activation interval, and default bucket per
-- scope; each partial predicate indexes only the state that must be singleton.

CREATE UNIQUE INDEX catalog_one_active_idx
ON bursar.catalog_revisions (tenant_id)
WHERE status = 'active';

CREATE UNIQUE INDEX catalog_one_open_activation_idx
ON bursar.catalog_activation_history (tenant_id)
WHERE deactivated_at IS null;

CREATE UNIQUE INDEX catalog_one_default_bucket_idx
ON bursar.catalog_buckets (tenant_id, catalog_revision_id)
WHERE is_default;

-- Resolve a revision's activation history in newest-first order.
CREATE INDEX catalog_activation_revision_idx
ON bursar.catalog_activation_history (tenant_id, catalog_revision_id, activated_at DESC);

-- Reverse relationships from plan policies and allowance buckets.
CREATE INDEX catalog_plans_credit_policy_idx
ON bursar.catalog_plans (tenant_id, catalog_revision_id, credit_policy_key)
WHERE credit_policy_key IS NOT null;

CREATE INDEX catalog_plans_admission_policy_idx
ON bursar.catalog_plans (tenant_id, catalog_revision_id, admission_policy_key)
WHERE admission_policy_key IS NOT null;

CREATE INDEX catalog_plans_allowance_bucket_idx
ON bursar.catalog_plans (tenant_id, catalog_revision_id, credit_allowance_bucket)
WHERE credit_allowance_bucket IS NOT null;

CREATE INDEX catalog_plan_features_feature_idx
ON bursar.catalog_plan_features (tenant_id, catalog_revision_id, feature_key);

-- Serve catalog discovery by trigger, plan, and bucket without scanning all
-- projections; optional cycle-grant buckets are indexed only when configured.
CREATE INDEX catalog_grant_programs_trigger_idx
ON bursar.catalog_grant_programs (tenant_id, catalog_revision_id, trigger_type);

CREATE INDEX catalog_offers_plan_idx
ON bursar.catalog_offers (tenant_id, catalog_revision_id, plan_key);

CREATE INDEX catalog_offers_cycle_bucket_idx
ON bursar.catalog_offers (tenant_id, catalog_revision_id, cycle_grant_bucket_key)
WHERE cycle_grant_bucket_key IS NOT null;

CREATE INDEX catalog_topups_bucket_idx
ON bursar.catalog_topups (tenant_id, catalog_revision_id, bucket_key);

-- Match provider objects by provider/environment/type/value and retain revision
-- as the final key for selecting the relevant catalog mapping.
CREATE INDEX catalog_provider_refs_active_lookup_idx
ON bursar.catalog_provider_refs (
    tenant_id,
    provider,
    provider_environment,
    lookup_type,
    lookup_value,
    catalog_revision_id
);

-- 2. Ledger, lots, usage, and outbox

-- Read an account ledger newest-first and follow optional correction/reference
-- or catalog lineage without indexing rows where those links are absent.
CREATE INDEX ledger_account_created_idx
ON bursar.credit_ledger_entries (tenant_id, account_id, created_at DESC, id DESC);

CREATE INDEX ledger_reference_idx
ON bursar.credit_ledger_entries (tenant_id, reference_entry_id)
WHERE reference_entry_id IS NOT null;

CREATE INDEX ledger_catalog_revision_idx
ON bursar.credit_ledger_entries (tenant_id, catalog_revision_id)
WHERE catalog_revision_id IS NOT null;

-- Order non-exhausted lots for spend selection; callers apply expiry eligibility,
-- while the worker index narrows further to non-exhausted rows with an expiry.
CREATE INDEX lots_available_idx
ON bursar.credit_lots (
    account_id,
    priority,
    expires_at,
    created_at,
    id
)
WHERE consumed < granted;

CREATE INDEX lots_expiry_worker_idx
ON bursar.credit_lots (tenant_id, expires_at, id)
WHERE expires_at IS NOT null AND consumed < granted;

-- Support bucket/source reconciliation and every reverse provenance traversal
-- through lot sources, allocations, and restorations.
CREATE INDEX credit_lots_catalog_bucket_idx
ON bursar.credit_lots (tenant_id, catalog_revision_id, bucket_key);

CREATE INDEX credit_lot_sources_lot_idx
ON bursar.credit_lot_sources (tenant_id, lot_id, created_at);

CREATE INDEX lot_allocations_lot_idx
ON bursar.credit_lot_allocations (tenant_id, lot_id);

CREATE INDEX lot_source_allocations_source_idx
ON bursar.credit_lot_source_allocations (tenant_id, lot_source_id);

CREATE INDEX lot_restorations_allocation_idx
ON bursar.credit_lot_restorations (tenant_id, original_allocation_id);

CREATE INDEX lot_restorations_lot_idx
ON bursar.credit_lot_restorations (tenant_id, lot_id);

CREATE INDEX lot_source_restorations_source_idx
ON bursar.credit_lot_source_restorations (
    tenant_id,
    source_allocation_id
);

-- Account history pages by event time, optionally excluding record-only telemetry.
CREATE INDEX usage_charge_account_event_idx
ON bursar.credit_usage_charges (tenant_id, account_id, event_at DESC, id DESC);

CREATE INDEX usage_charge_account_billable_event_idx
ON bursar.credit_usage_charges (account_id, event_at DESC, id DESC)
WHERE billing_disposition = 'billable';

-- Cover allowance reconciliation only for charges that consumed allowance,
-- keeping the partial index small and covering tenant RLS and reversal lookups.
CREATE INDEX usage_charge_allowance_window_idx
ON bursar.credit_usage_charges (
    account_id,
    plan_id,
    catalog_revision_id,
    event_at
)
INCLUDE (allowance_covered, tenant_id, id)
WHERE allowance_covered > 0;

-- The retention worker processes record-only telemetry across all tenants.
CREATE INDEX credit_usage_charges_record_only_retention_idx
ON bursar.credit_usage_charges (event_at, id)
WHERE billing_disposition = 'record_only';

-- Keyset-page a tenant's retained receipts during a backend cutover and bound
-- partial-day analytics to that tenant's event interval.
CREATE INDEX usage_charge_tenant_event_idx
ON bursar.credit_usage_charges (tenant_id, event_at, id);

-- Resolve reference metadata without indexing rows lacking a reference.
CREATE INDEX usage_payload_reference_idx ON bursar.usage_charge_payloads (
    tenant_id,
    pg_catalog.hashtext(COALESCE(metadata ->> 'referenceId', metadata ->> 'reference_id'))
)
WHERE COALESCE(metadata ->> 'referenceId', metadata ->> 'reference_id') IS NOT null;

-- The payload PK (event_at, charge_id) already pins a single row for each join.
-- Analytics scans all accounts within a tenant and a half-open range of UTC days.
CREATE INDEX usage_rollup_tenant_day_idx
ON bursar.usage_daily_rollups (tenant_id, usage_day);

CREATE INDEX usage_rollup_account_day_idx
ON bursar.usage_daily_rollups (tenant_id, account_id, usage_day);

-- Order global and topic workers by the next actionable instant: availability
-- for pending rows or lease expiry for processing rows; terminal states are omitted.
CREATE INDEX event_outbox_claimable_idx
ON bursar.event_outbox (available_at, created_at, id)
WHERE status IN ('pending', 'processing');

CREATE INDEX event_outbox_topic_claimable_idx
ON bursar.event_outbox (topic, available_at, created_at, id)
WHERE status IN ('pending', 'processing');

-- Webhook replay and pseudonymization are the only aggregate lookups.
CREATE INDEX event_outbox_webhook_idx
ON bursar.event_outbox (tenant_id, aggregate_id)
WHERE topic = 'billing.webhook_received';

CREATE INDEX event_outbox_retention_idx
ON bursar.event_outbox (created_at, id)
WHERE status = 'delivered' OR payload ->> 'delivery_required' IS DISTINCT FROM 'true';

CREATE INDEX event_outbox_delivered_retention_idx
ON bursar.event_outbox (delivered_at, id)
WHERE status = 'delivered';

-- Mirror claim, status, and dead-letter investigation paths inside one tenant so
-- tenant-scoped workers and support queries avoid global scans.
CREATE INDEX event_outbox_tenant_claimable_idx
ON bursar.event_outbox (tenant_id, available_at, created_at, id)
WHERE status IN ('pending', 'processing');

CREATE INDEX event_outbox_tenant_status_idx
ON bursar.event_outbox (tenant_id, status);

CREATE INDEX event_outbox_tenant_dead_letter_idx
ON bursar.event_outbox (tenant_id, created_at, id)
WHERE status = 'dead_letter';

-- A debit can back only one usage charge; zero-charge facts have no link.
CREATE UNIQUE INDEX credit_usage_charges_ledger_entry_idx
ON bursar.credit_usage_charges (tenant_id, ledger_entry_id, account_id)
WHERE ledger_entry_id IS NOT null;

-- 3. Plan, quota, and lease operations

CREATE INDEX plan_assignment_source_idx
ON bursar.account_plan_assignments (tenant_id, source_id)
WHERE source_id IS NOT null;

CREATE INDEX plan_assignment_history_source_idx
ON bursar.account_plan_assignment_history (tenant_id, source_id)
WHERE source_id IS NOT null;

-- Resolve historical quota checks for one account and pinned plan.
CREATE INDEX plan_assignment_history_account_idx
ON bursar.account_plan_assignment_history (
    tenant_id, account_id, plan_id, catalog_revision_id, starts_at DESC
);

-- Permit one scheduled change per account/kind and feed the due worker directly
-- by effective time; terminal change history does not occupy either index.
CREATE UNIQUE INDEX one_open_plan_assignment_change_idx
ON bursar.plan_assignment_changes (account_id, change_kind)
WHERE state = 'scheduled';

CREATE INDEX plan_assignment_changes_due_idx
ON bursar.plan_assignment_changes (tenant_id, effective_at, id)
WHERE state = 'scheduled';

-- The unique window keys cover admission. Support reverse lookups during rollout.
CREATE INDEX allowance_windows_plan_idx
ON bursar.allowance_windows (tenant_id, plan_id, catalog_revision_id);

CREATE INDEX quota_windows_plan_idx
ON bursar.quota_windows (tenant_id, plan_id, catalog_revision_id, quota_key);

-- Each plan revision has one operation and measure per quota key. Filter
-- those two values on the matching rows across revisions, keeping three
-- potentially 255-character keys out of a single B-tree entry.
CREATE INDEX quota_usage_events_lineage_idx
ON bursar.quota_usage_events (
    tenant_id,
    account_id,
    quota_key,
    event_at DESC
);

-- Drive event retention and reverse correction/charge lookups; optional lineage
-- indexes exclude the common rows with no correction or linked charge.
CREATE INDEX quota_usage_events_retention_idx
ON bursar.quota_usage_events (event_at, id);

CREATE INDEX quota_usage_events_correction_idx
ON bursar.quota_usage_events (tenant_id, correction_of_event_id)
WHERE correction_of_event_id IS NOT null;

CREATE INDEX quota_usage_events_charge_idx
ON bursar.quota_usage_events (tenant_id, usage_charge_id, account_id)
WHERE usage_charge_id IS NOT null;

CREATE INDEX quota_events_charge_idx
ON bursar.quota_events (tenant_id, usage_charge_id, account_id)
WHERE usage_charge_id IS NOT null;

CREATE INDEX quota_events_retention_idx
ON bursar.quota_events (created_at, id);

-- Only unreleased quota reservations contribute to admission.
CREATE INDEX credit_lease_quota_active_idx
ON bursar.credit_lease_quota_reservations (
    tenant_id,
    catalog_quota_id,
    lease_id
)
WHERE released_at IS null;

-- Count and expire active leases by account/operation, excluding terminal rows
-- that cannot consume concurrency or reserved balance.
CREATE INDEX active_leases_idx
ON bursar.credit_leases (account_id, expires_at)
WHERE status = 'active';

-- The tenant-scoped expiry worker has no account filter and claims the oldest
-- due leases first. Keep its bounded scan independent of other tenants and
-- already-terminal leases.
CREATE INDEX active_lease_expiry_worker_idx
ON bursar.credit_leases (tenant_id, expires_at, id)
WHERE status = 'active';

-- Find terminal leases that still carry purgeable dimensions or metadata; empty
-- terminal receipts need no payload-cleanup work and stay out of the index.
CREATE INDEX terminal_lease_payload_retention_idx
ON bursar.credit_leases (updated_at, id)
WHERE status IN ('settled', 'released', 'expired')
AND (
    dimensions <> '{}'::jsonb
    OR metadata <> '{}'::jsonb
);

-- Cover active allowance reservations for a plan/revision, returning the exact
-- reserved value from the index and excluding zero-reservation leases.
CREATE INDEX active_plan_allowance_leases_idx
ON bursar.credit_leases (
    account_id,
    plan_id,
    catalog_revision_id,
    expires_at
)
INCLUDE (reserved_allowance)
WHERE status = 'active' AND reserved_allowance > 0;

-- The revision prefix supports the revision FK and the longer key covers the plan FK.
CREATE INDEX credit_leases_revision_plan_idx
ON bursar.credit_leases (tenant_id, catalog_revision_id, plan_id);

-- 4. Team, grant, and migration lookups

-- Resolve team membership by subject and cover active role/spend-cap checks;
-- departed members remain history but are omitted from authorization lookups.
CREATE INDEX credit_team_members_subject_idx
ON bursar.credit_team_members (tenant_id, subject_id);

CREATE INDEX credit_team_members_active_team_idx
ON bursar.credit_team_members (team_id, role, subject_id)
INCLUDE (spend_cap, created_at)
WHERE left_at IS null;

-- Spend caps and team statements both sum the amounts by member.
CREATE INDEX credit_team_usage_member_idx
ON bursar.credit_team_usage_charges (tenant_id, team_id, subject_id) INCLUDE (amount);

-- Trace qualifying grant events by subject/referrer and omit absent referrers.
CREATE INDEX grant_program_events_subject_idx
ON bursar.grant_program_events (tenant_id, subject_id, occurred_at DESC);

CREATE INDEX grant_program_events_referrer_idx
ON bursar.grant_program_events (tenant_id, referrer_subject_id)
WHERE referrer_subject_id IS NOT null;

-- Find migrations by source/target plan; a NULL source means an all-plan rollout
-- and is excluded from the source-specific path.
CREATE INDEX credit_plan_migrations_from_plan_idx
ON bursar.credit_plan_migrations (tenant_id, from_plan_id)
WHERE from_plan_id IS NOT null;

CREATE INDEX credit_plan_migrations_to_plan_idx
ON bursar.credit_plan_migrations (tenant_id, to_plan_id);

-- 5. Billing lifecycle and worker lookups

-- Match list_billing_subscriptions and the tenant's bounded grace-expiry scan.
CREATE INDEX billing_subscriptions_subject_idx
ON bursar.billing_subscriptions (tenant_id, subject_id, provider_environment, created_at, id);

CREATE INDEX billing_subscriptions_offer_idx
ON bursar.billing_subscriptions (tenant_id, offer_id, catalog_revision_id);

CREATE INDEX billing_subscriptions_entitlement_event_idx
ON bursar.billing_subscriptions (tenant_id, entitlement_billing_event_id)
WHERE entitlement_billing_event_id IS NOT null;

CREATE INDEX billing_subscriptions_expired_grace_idx
ON bursar.billing_subscriptions (tenant_id, grace_ends_at, id)
WHERE status = 'past_due'
AND grace_ends_at IS NOT null
AND grace_expired_at IS null;

-- Select at most one entitlement source per tenant subject/environment.
CREATE UNIQUE INDEX one_selected_entitlement_idx
ON bursar.billing_subscriptions (tenant_id, subject_id, provider_environment)
WHERE entitlement_selected_at IS NOT null AND entitlement_deselected_at IS null;

CREATE INDEX billing_payments_tenant_topup_idx
ON bursar.billing_payments (tenant_id, topup_id)
WHERE topup_id IS NOT null;

CREATE INDEX billing_events_tenant_resolved_topup_idx
ON bursar.billing_events (tenant_id, resolved_topup_id)
WHERE resolved_topup_id IS NOT null;

CREATE UNIQUE INDEX billing_events_dodo_precise_identity_idx
ON bursar.billing_events (tenant_id, provider_environment, dodo_precise_identity text_pattern_ops)
WHERE dodo_precise_identity IS NOT null;

-- The same key serves exact webhook deduplication and legacy Dodo prefix ranges.
CREATE UNIQUE INDEX billing_events_provider_event_idx
ON bursar.billing_events (tenant_id, provider, provider_environment, provider_event_id text_pattern_ops);

-- Keep durable webhook attribution queryable for subject privacy workflows;
-- unattributed provider envelopes stay out of this index until reconciled.
CREATE INDEX billing_events_subject_idx
ON bursar.billing_events (tenant_id, subject_id)
WHERE subject_id IS NOT null;

-- Reuse the first catalog pin across deliveries for one provider payment.
CREATE INDEX billing_events_topup_claim_idx
ON bursar.billing_events (
    tenant_id, provider, provider_environment, settlement_reference, created_at, id
)
WHERE event_type = 'payment.succeeded' AND resolved_topup_id IS NOT null;

-- Investigate subject-associated conflicts without bloating the index with
-- provider conflicts that have not yet resolved to a subject.
CREATE INDEX billing_subscription_conflicts_subject_idx
ON bursar.billing_subscription_conflicts (tenant_id, subject_id)
WHERE subject_id IS NOT null;

-- A payment can fund one purchase or cycle. An invoice-funded cycle may have
-- no payment, and multiple webhook deliveries can describe the same cycle.
CREATE UNIQUE INDEX billing_credit_grants_payment_uidx
ON bursar.billing_credit_grants (tenant_id, payment_id)
WHERE payment_id IS NOT null;

CREATE UNIQUE INDEX billing_credit_grants_subscription_cycle_idx
ON bursar.billing_credit_grants (tenant_id, subscription_id, cycle_reference)
WHERE subscription_id IS NOT null;

CREATE INDEX billing_credit_grants_offer_idx
ON bursar.billing_credit_grants (tenant_id, offer_id, catalog_revision_id)
WHERE offer_id IS NOT null;

CREATE INDEX billing_credit_grants_subject_subscription_idx
ON bursar.billing_credit_grants (tenant_id, subject_id, subscription_id);

CREATE INDEX billing_credit_grants_topup_idx
ON bursar.billing_credit_grants (tenant_id, topup_id, catalog_revision_id)
WHERE topup_id IS NOT null;

CREATE UNIQUE INDEX billing_credit_grants_ledger_entry_idx
ON bursar.billing_credit_grants (tenant_id, ledger_entry_id);

CREATE UNIQUE INDEX billing_credit_grants_event_idx
ON bursar.billing_credit_grants (tenant_id, billing_event_id)
WHERE billing_event_id IS NOT null;

-- Reconcile refunds against payments and their grant/clawback ledger mappings.
CREATE INDEX billing_refunds_payment_idx
ON bursar.billing_refunds (tenant_id, payment_id);

CREATE INDEX billing_refund_grants_grant_idx
ON bursar.billing_refund_grants (tenant_id, grant_id);

CREATE UNIQUE INDEX billing_refund_grants_ledger_entry_idx
ON bursar.billing_refund_grants (tenant_id, ledger_entry_id)
WHERE ledger_entry_id IS NOT null;

-- Permit one awaiting/scheduled change per subscription and support both old and
-- new offer reverse lookups for revision-aware transition processing.
CREATE UNIQUE INDEX open_subscription_changes_idx
ON bursar.billing_subscription_changes (tenant_id, subscription_id)
WHERE state IN ('awaiting_payment', 'scheduled');

CREATE INDEX billing_subscription_changes_from_offer_idx
ON bursar.billing_subscription_changes (
    tenant_id,
    from_offer_id,
    from_catalog_revision_id
);

CREATE INDEX billing_subscription_changes_to_offer_idx
ON bursar.billing_subscription_changes (tenant_id, to_offer_id, to_catalog_revision_id);

-- Permit only one nonterminal/uncertain recharge per subject and environment,
-- closing the concurrency gap before an attempt reaches provider settlement.
CREATE UNIQUE INDEX billing_auto_recharge_one_active
ON bursar.billing_auto_recharge_attempts (
    tenant_id,
    subject_id,
    provider_environment
)
WHERE state IN (
    'claimed', 'submitted', 'processing', 'unknown', 'action_required'
);

-- Deduplicate provider attempts once an external identifier is known, while
-- excluding pre-submission rows that legitimately have no identifier yet.
CREATE UNIQUE INDEX billing_auto_recharge_provider_attempt_unique
ON bursar.billing_auto_recharge_attempts (
    tenant_id,
    provider,
    provider_environment,
    provider_attempt_id
)
WHERE provider_attempt_id IS NOT null;

-- Use the same attempt states for the admission window and status count.
CREATE INDEX billing_auto_recharge_profiles_topup_idx
ON bursar.billing_auto_recharge_profiles (tenant_id, topup_id, catalog_revision_id)
WHERE topup_id IS NOT null;

CREATE INDEX billing_auto_recharge_attempt_count_idx
ON bursar.billing_auto_recharge_attempts (
    tenant_id,
    subject_id,
    provider_environment,
    created_at
)
WHERE state IN (
    'submitted', 'processing', 'unknown', 'succeeded', 'action_required'
);

CREATE INDEX billing_auto_recharge_attempts_topup_idx
ON bursar.billing_auto_recharge_attempts (tenant_id, topup_id, catalog_revision_id);

-- Read invoices newest-first by effective period, follow optional subscriptions,
-- and support dispute investigation from subject or payment when populated.
CREATE INDEX billing_invoices_subject_idx
ON bursar.billing_invoices (
    tenant_id,
    subject_id,
    provider_environment,
    (COALESCE(period_end, created_at)) DESC,
    id DESC
);

CREATE INDEX billing_invoices_subscription_idx
ON bursar.billing_invoices (tenant_id, subscription_id, subject_id, provider, provider_environment)
WHERE subscription_id IS NOT null;

CREATE INDEX billing_disputes_subject_payment_idx
ON bursar.billing_disputes (tenant_id, subject_id, payment_id, provider, provider_environment);

-- 6. Referencing-side foreign-key support

-- Add reverse lookups where the existing keys cannot already locate
-- referencing rows during a parent update or deletion.
CREATE INDEX billing_checkout_intents_revision_fk_idx
ON bursar.billing_checkout_intents (tenant_id, catalog_revision_id);

CREATE INDEX billing_subscription_conflicts_event_fk_idx
ON bursar.billing_subscription_conflicts (tenant_id, billing_event_id)
WHERE billing_event_id IS NOT null;

CREATE INDEX billing_subscription_conflicts_existing_fk_idx
ON bursar.billing_subscription_conflicts (tenant_id, existing_subscription_id)
WHERE existing_subscription_id IS NOT null;

CREATE INDEX catalog_grant_awards_bucket_fk_idx
ON bursar.catalog_grant_awards (tenant_id, catalog_revision_id, bucket_key);

CREATE INDEX credit_lease_quota_window_fk_idx
ON bursar.credit_lease_quota_reservations (tenant_id, quota_window_id)
WHERE quota_window_id IS NOT null;

CREATE INDEX credit_leases_allowance_window_fk_idx
ON bursar.credit_leases (tenant_id, allowance_window_id, account_id)
WHERE allowance_window_id IS NOT null;

CREATE INDEX credit_usage_charges_revision_plan_idx
ON bursar.credit_usage_charges (tenant_id, catalog_revision_id, plan_id)
WHERE catalog_revision_id IS NOT null;

CREATE INDEX grant_award_executions_award_idx
ON bursar.grant_award_executions (
    tenant_id,
    catalog_grant_award_id,
    grant_program_id
);

CREATE INDEX grant_award_executions_recipient_fk_idx
ON bursar.grant_award_executions (tenant_id, recipient_subject_id);

CREATE INDEX grant_program_events_program_revision_fk_idx
ON bursar.grant_program_events (tenant_id, grant_program_id, catalog_revision_id);

CREATE INDEX plan_assignment_changes_from_plan_fk_idx
ON bursar.plan_assignment_changes (tenant_id, from_plan_id);

CREATE INDEX plan_assignment_changes_to_plan_fk_idx
ON bursar.plan_assignment_changes (tenant_id, to_plan_id);

CREATE INDEX quota_usage_events_catalog_quota_fk_idx
ON bursar.quota_usage_events (tenant_id, catalog_quota_id);

CREATE INDEX quota_usage_events_plan_revision_fk_idx
ON bursar.quota_usage_events (tenant_id, plan_id, catalog_revision_id);

CREATE INDEX plan_assignment_history_plan_fk_idx
ON bursar.account_plan_assignment_history (tenant_id, plan_id, catalog_revision_id, plan_key);

CREATE INDEX plan_assignments_plan_fk_idx
ON bursar.account_plan_assignments (tenant_id, plan_id, catalog_revision_id, plan_key);

CREATE INDEX lease_reservations_quota_idx
ON bursar.credit_lease_quota_reservations (tenant_id, catalog_quota_id);

-- One usage receipt settles at most one lease.
CREATE UNIQUE INDEX credit_leases_usage_charge_idx
ON bursar.credit_leases (tenant_id, usage_charge_id)
WHERE usage_charge_id IS NOT null;

CREATE INDEX credit_lots_account_idx
ON bursar.credit_lots (tenant_id, account_id);

CREATE UNIQUE INDEX credit_team_usage_ledger_entry_idx
ON bursar.credit_team_usage_charges (tenant_id, ledger_entry_id)
WHERE ledger_entry_id IS NOT null;

CREATE INDEX plan_assignment_changes_account_idx
ON bursar.plan_assignment_changes (tenant_id, account_id);

CREATE INDEX billing_checkout_intents_account_fk_idx
ON bursar.billing_checkout_intents (tenant_id, account_id);

-- Reversal and funding-window foreign key lookups.
CREATE INDEX credit_usage_charges_allowance_window_idx
ON bursar.credit_usage_charges (tenant_id, allowance_window_id, account_id)
WHERE allowance_window_id IS NOT null;
CREATE INDEX usage_charge_reversals_refund_entry_idx
ON bursar.usage_charge_reversals (tenant_id, refund_entry_id, account_id)
WHERE refund_entry_id IS NOT null;

CREATE INDEX quota_usage_events_window_idx
ON bursar.quota_usage_events (tenant_id, account_id, quota_window_id)
WHERE quota_window_id IS NOT null;

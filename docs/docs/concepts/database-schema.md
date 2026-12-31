---
title: Database schema
sidebar_label: Database schema
description: Generated ERD for Bursar's PostgreSQL schema.
toc_max_heading_level: 2
mdx:
  format: mdx
---

{/* Generated from PostgreSQL by docs/scripts/generate_erd.py; do not edit manually. */}

import SchemaErd from "@site/src/components/SchemaErd";

# Database schema

This reference groups the migrated parent tables by function. Each entry uses the database table comment and links to its direct foreign-key targets. Partitioned tables appear once under the parent name. Use the complete diagram for columns, key order, optionality, and uniqueness.

When joining tenant data, match `tenant_id` along with the record ID. For example, `credit_lots(tenant_id, account_id)` references `credit_accounts(tenant_id, id)`.

The catalog revision's `source_document` holds the full pricing configuration. For credit audits, subtract lot allocations from the magnitude of a debit to find the unfunded amount. For a credit, subtract lot contributions and refund restorations to find the amount that repaid debt.

Regenerate this page with `BURSAR_ERD_DATABASE_URL` pointing to a disposable database migrated with `bursar migrate`, then run `bun run generate:erd` in `docs/`.

## Tenant and operations

### `event_outbox` {/* #table-event-outbox */}

Claimable versioned events for optional sinks; delivered payloads are retention-bounded while required undelivered events remain replayable.

References [`tenants`](#table-tenants).

### `schema_migrations` {/* #table-schema-migrations */}

Schema metadata.

### `storage_settings` {/* #table-storage-settings */}

Singleton PostgreSQL hot-storage retention, lateness, and maintenance policy.

### `subjects` {/* #table-subjects */}

Stable application principals that own credit and billing state, with irreversible financial pseudonymization state.

References [`tenants`](#table-tenants).

### `tenants` {/* #table-tenants */}

SaaS tenant boundary for all Bursar catalog, credit, billing, and usage data.

## Catalog

### `catalog_activation_history` {/* #table-catalog-activation-history */}

Activation intervals closed on supersession.

References [`catalog_revisions`](#table-catalog-revisions).

### `catalog_admission_policies` {/* #table-catalog-admission-policies */}

Default concurrent-work admission policies projected from the catalog.

References [`catalog_revisions`](#table-catalog-revisions).

### `catalog_auto_recharge_policies` {/* #table-catalog-auto-recharge-policies */}

Auto-recharge policy projections from catalog configuration.

References [`catalog_revisions`](#table-catalog-revisions), [`catalog_topups`](#table-catalog-topups).

### `catalog_buckets` {/* #table-catalog-buckets */}

Credit bucket projections for a catalog revision.

References [`catalog_revisions`](#table-catalog-revisions).

### `catalog_credit_policies` {/* #table-catalog-credit-policies */}

Credit consumption, debt, and enforcement policies projected from the catalog.

References [`catalog_revisions`](#table-catalog-revisions).

### `catalog_entitlement_features` {/* #table-catalog-entitlement-features */}

Typed entitlement feature definitions and defaults.

References [`catalog_revisions`](#table-catalog-revisions).

### `catalog_grant_awards` {/* #table-catalog-grant-awards */}

Per-recipient credit awards belonging to grant programs.

References [`catalog_buckets`](#table-catalog-buckets), [`catalog_grant_programs`](#table-catalog-grant-programs).

### `catalog_grant_programs` {/* #table-catalog-grant-programs */}

Promotional, referral, manual, and account-creation grant programs.

References [`catalog_revisions`](#table-catalog-revisions).

### `catalog_offers` {/* #table-catalog-offers */}

Subscription offer projections for a catalog revision.

References [`catalog_buckets`](#table-catalog-buckets), [`catalog_plans`](#table-catalog-plans), [`catalog_revisions`](#table-catalog-revisions).

### `catalog_plan_features` {/* #table-catalog-plan-features */}

Typed feature values granted by a plan.

References [`catalog_entitlement_features`](#table-catalog-entitlement-features), [`catalog_plans`](#table-catalog-plans).

### `catalog_plan_quotas` {/* #table-catalog-plan-quotas */}

Plan-level numeric usage quota policies.

References [`catalog_plans`](#table-catalog-plans).

### `catalog_plans` {/* #table-catalog-plans */}

Plan projections and policy defaults for a catalog revision.

References [`catalog_admission_policies`](#table-catalog-admission-policies), [`catalog_buckets`](#table-catalog-buckets), [`catalog_credit_policies`](#table-catalog-credit-policies), [`catalog_revisions`](#table-catalog-revisions).

### `catalog_provider_refs` {/* #table-catalog-provider-refs */}

Provider lookup references projected from catalog configuration.

References [`catalog_revisions`](#table-catalog-revisions).

### `catalog_revisions` {/* #table-catalog-revisions */}

Immutable published pricing/configuration revisions.

References [`tenants`](#table-tenants).

### `catalog_topups` {/* #table-catalog-topups */}

Credit top-up projections for a catalog revision.

References [`catalog_buckets`](#table-catalog-buckets), [`catalog_revisions`](#table-catalog-revisions).

## Accounts and ledger

### `credit_accounts` {/* #table-credit-accounts */}

Canonical monetary balance per subject/account kind.

References [`subjects`](#table-subjects).

### `credit_ledger_entries` {/* #table-credit-ledger-entries */}

Append-only monetary ledger and balance snapshots.

References [`catalog_revisions`](#table-catalog-revisions), [`credit_accounts`](#table-credit-accounts).

### `credit_lot_allocations` {/* #table-credit-lot-allocations */}

Allocation of debit ledger entries to credit lots.

References [`credit_ledger_entries`](#table-credit-ledger-entries), [`credit_lots`](#table-credit-lots).

### `credit_lot_restorations` {/* #table-credit-lot-restorations */}

Append-only audit of credits restored to their original lots.

References [`credit_ledger_entries`](#table-credit-ledger-entries), [`credit_lot_allocations`](#table-credit-lot-allocations), [`credit_lots`](#table-credit-lots).

### `credit_lot_source_allocations` {/* #table-credit-lot-source-allocations */}

Allocation of lot consumption to individual grant sources inside merged lots.

References [`credit_lot_allocations`](#table-credit-lot-allocations), [`credit_lot_sources`](#table-credit-lot-sources).

### `credit_lot_source_restorations` {/* #table-credit-lot-source-restorations */}

Source-level restoration audit preserving provenance when usage is refunded.

References [`credit_lot_restorations`](#table-credit-lot-restorations), [`credit_lot_source_allocations`](#table-credit-lot-source-allocations).

### `credit_lot_sources` {/* #table-credit-lot-sources */}

Many-to-one provenance for grants merged into a spendable credit lot.

References [`credit_ledger_entries`](#table-credit-ledger-entries), [`credit_lots`](#table-credit-lots).

### `credit_lots` {/* #table-credit-lots */}

Bucket-level credit grants with consumption and expiry state.

References [`catalog_buckets`](#table-catalog-buckets), [`credit_accounts`](#table-credit-accounts), [`credit_ledger_entries`](#table-credit-ledger-entries).

## Usage and leases

### `cancelled_charge_keys` {/* #table-cancelled-charge-keys */}

Account-scoped charge keys permanently fenced against late posting after cancellation.

References [`credit_accounts`](#table-credit-accounts).

### `credit_lease_quota_reservations` {/* #table-credit-lease-quota-reservations */}

Per-quota capacity reserved by an active credit lease.

References [`catalog_plan_quotas`](#table-catalog-plan-quotas), [`credit_leases`](#table-credit-leases), [`quota_windows`](#table-quota-windows).

### `credit_leases` {/* #table-credit-leases */}

Temporary credit and concurrent-operation admission reservations.

References [`allowance_windows`](#table-allowance-windows), [`catalog_plans`](#table-catalog-plans), [`catalog_revisions`](#table-catalog-revisions), [`credit_accounts`](#table-credit-accounts), [`credit_usage_charges`](#table-credit-usage-charges).

### `credit_usage_charges` {/* #table-credit-usage-charges */}

Common idempotent usage journal for permanent billable receipts and retention-bound record-only workflow telemetry.

References [`allowance_windows`](#table-allowance-windows), [`catalog_plans`](#table-catalog-plans), [`catalog_revisions`](#table-catalog-revisions), [`credit_accounts`](#table-credit-accounts), [`credit_ledger_entries`](#table-credit-ledger-entries).

### `usage_backend_cutover_items` {/* #table-usage-backend-cutover-items */}

Temporary verified usage identities for a tenant backend cutover.

References [`credit_usage_charges`](#table-credit-usage-charges).

### `usage_charge_payloads` {/* #table-usage-charge-payloads */}

Retention-bounded usage details, dimensions and metadata. Pricing comes from the immutable charge.

References [`credit_usage_charges`](#table-credit-usage-charges).

### `usage_charge_reversals` {/* #table-usage-charge-reversals */}

Immutable receipts for atomic failed-usage reversals, including restored allowance and remaining debit refund.

References [`credit_ledger_entries`](#table-credit-ledger-entries), [`credit_usage_charges`](#table-credit-usage-charges).

### `usage_daily_rollups` {/* #table-usage-daily-rollups */}

Sharded daily spend and charge counts by account and model in UTC.

References [`credit_accounts`](#table-credit-accounts).

### `usage_rollup_contributions` {/* #table-usage-rollup-contributions */}

Compact deduplication evidence for retained daily usage rollups.

References [`credit_usage_charges`](#table-credit-usage-charges).

## Plans, quotas, and grants

### `account_plan_assignment_history` {/* #table-account-plan-assignment-history */}

Append-only effective-dated plan assignment history.

References [`billing_subscriptions`](#table-billing-subscriptions), [`catalog_plans`](#table-catalog-plans), [`credit_accounts`](#table-credit-accounts).

### `account_plan_assignments` {/* #table-account-plan-assignments */}

Current effective plan assignment for each account.

References [`billing_subscriptions`](#table-billing-subscriptions), [`catalog_plans`](#table-catalog-plans), [`credit_accounts`](#table-credit-accounts).

### `allowance_windows` {/* #table-allowance-windows */}

Allowance consumption and reservation state per policy window.

References [`catalog_plans`](#table-catalog-plans), [`credit_accounts`](#table-credit-accounts).

### `credit_plan_migrations` {/* #table-credit-plan-migrations */}

Batched account migration cursors between plans.

References [`catalog_plans`](#table-catalog-plans).

### `grant_award_executions` {/* #table-grant-award-executions */}

Append-only recipient-level executions of catalog grant awards.

References [`catalog_grant_awards`](#table-catalog-grant-awards), [`credit_ledger_entries`](#table-credit-ledger-entries), [`grant_program_events`](#table-grant-program-events), [`subjects`](#table-subjects).

### `grant_program_events` {/* #table-grant-program-events */}

Idempotent business events that can execute catalog grant programs.

References [`catalog_grant_programs`](#table-catalog-grant-programs), [`subjects`](#table-subjects).

### `plan_assignment_changes` {/* #table-plan-assignment-changes */}

Scheduled or applied plan changes used for renewal-safe rollouts.

References [`catalog_plans`](#table-catalog-plans), [`credit_accounts`](#table-credit-accounts).

### `quota_events` {/* #table-quota-events */}

Idempotent quota threshold and blocked-admission notifications.

References [`credit_usage_charges`](#table-credit-usage-charges), [`quota_windows`](#table-quota-windows).

### `quota_usage_events` {/* #table-quota-usage-events */}

Immutable metered quota deltas supporting rolling windows, late events, and corrections.

References [`catalog_plan_quotas`](#table-catalog-plan-quotas), [`catalog_plans`](#table-catalog-plans), [`credit_accounts`](#table-credit-accounts), [`credit_usage_charges`](#table-credit-usage-charges), [`quota_windows`](#table-quota-windows).

### `quota_windows` {/* #table-quota-windows */}

Current numeric usage and reservations for plan quota windows.

References [`catalog_plans`](#table-catalog-plans), [`credit_accounts`](#table-credit-accounts).

## Teams

### `credit_team_members` {/* #table-credit-team-members */}

Durable memberships; inactive rows retain historical usage and lifetime spend.

References [`credit_teams`](#table-credit-teams), [`subjects`](#table-subjects).

### `credit_team_usage_charges` {/* #table-credit-team-usage-charges */}

Member-attributed team usage used for audit and atomic member spend-cap enforcement.

References [`credit_ledger_entries`](#table-credit-ledger-entries), [`credit_team_members`](#table-credit-team-members).

### `credit_teams` {/* #table-credit-teams */}

Team principals backed by team credit accounts.

References [`subjects`](#table-subjects).

## Billing

### `billing_auto_recharge_attempts` {/* #table-billing-auto-recharge-attempts */}

Claimable auto-recharge attempts and provider outcomes.

References [`catalog_topups`](#table-catalog-topups), [`subjects`](#table-subjects).

### `billing_auto_recharge_profiles` {/* #table-billing-auto-recharge-profiles */}

Canonical auto-recharge configuration per subject and provider environment.

References [`catalog_topups`](#table-catalog-topups), [`subjects`](#table-subjects).

### `billing_checkout_intents` {/* #table-billing-checkout-intents */}

Idempotent checkout intents and provider references.

References [`catalog_revisions`](#table-catalog-revisions), [`subjects`](#table-subjects).

### `billing_credit_grants` {/* #table-billing-credit-grants */}

Credit grants linked to billing payments, subscriptions, or top-ups.

References [`billing_events`](#table-billing-events), [`billing_payments`](#table-billing-payments), [`billing_subscriptions`](#table-billing-subscriptions), [`catalog_offers`](#table-catalog-offers), [`catalog_topups`](#table-catalog-topups), [`credit_ledger_entries`](#table-credit-ledger-entries), [`subjects`](#table-subjects).

### `billing_customers` {/* #table-billing-customers */}

Provider customer identities linked to subjects.

References [`subjects`](#table-subjects).

### `billing_disputes` {/* #table-billing-disputes */}

Provider dispute records and linked payment context.

References [`billing_payments`](#table-billing-payments).

### `billing_event_payloads` {/* #table-billing-event-payloads */}

Retention-bounded raw provider webhook envelopes, partitioned by receipt time.

References [`billing_events`](#table-billing-events).

### `billing_events` {/* #table-billing-events */}

Permanent claim, digest, archive-pointer, and processing state for provider webhooks.

References [`catalog_topups`](#table-catalog-topups), [`subjects`](#table-subjects), [`tenants`](#table-tenants).

### `billing_invoices` {/* #table-billing-invoices */}

Provider invoice records associated with billing state.

References [`billing_subscriptions`](#table-billing-subscriptions), [`subjects`](#table-subjects).

### `billing_payments` {/* #table-billing-payments */}

Provider payment records, invoice correlation, source metadata, and settlement state.

References [`catalog_topups`](#table-catalog-topups), [`subjects`](#table-subjects).

### `billing_preferences` {/* #table-billing-preferences */}

Subject-level billing notification and payment preferences.

References [`subjects`](#table-subjects).

### `billing_refund_grants` {/* #table-billing-refund-grants */}

Credit reversals allocated to billing refunds.

References [`billing_credit_grants`](#table-billing-credit-grants), [`billing_refunds`](#table-billing-refunds), [`credit_ledger_entries`](#table-credit-ledger-entries).

### `billing_refunds` {/* #table-billing-refunds */}

Provider refund records, source metadata, payment-identity validation, and reconciliation state.

References [`billing_payments`](#table-billing-payments).

### `billing_subscription_changes` {/* #table-billing-subscription-changes */}

Scheduled and payment-gated subscription transitions.

References [`billing_subscriptions`](#table-billing-subscriptions), [`catalog_offers`](#table-catalog-offers).

### `billing_subscription_conflicts` {/* #table-billing-subscription-conflicts */}

Append-only audit of duplicate current-subscription admissions requiring reconciliation.

References [`billing_events`](#table-billing-events), [`billing_subscriptions`](#table-billing-subscriptions), [`subjects`](#table-subjects), [`tenants`](#table-tenants).

### `billing_subscriptions` {/* #table-billing-subscriptions */}

Provider subscription state, latest entitlement selection interval and past-due grace state.

References [`billing_events`](#table-billing-events), [`catalog_offers`](#table-catalog-offers), [`subjects`](#table-subjects).

## Complete relationship diagram

Each line represents a foreign key. Labels list child and parent columns in key order. Symbols show optionality and uniqueness.

<details className="schema-erd">
<summary>Show complete ERD</summary>

<SchemaErd>

```mermaid
erDiagram
    account_plan_assignment_history {
        uuid tenant_id FK
        uuid assignment_id PK
        uuid account_id FK
        uuid plan_id FK
        uuid catalog_revision_id FK
        text plan_key FK
        boolean catalog_revision_pinned
        text source_type
        uuid source_id FK
        timestamp_with_time_zone starts_at
        timestamp_with_time_zone ends_at PK
        timestamp_with_time_zone replaced_at
        text replacement_reason
    }
    account_plan_assignments {
        uuid tenant_id PK,FK
        uuid account_id PK,FK
        uuid assignment_id
        uuid plan_id FK
        uuid catalog_revision_id FK
        text plan_key FK
        boolean catalog_revision_pinned
        text source_type
        uuid source_id FK
        timestamp_with_time_zone starts_at
        timestamp_with_time_zone ends_at
        timestamp_with_time_zone created_at
    }
    allowance_windows {
        uuid tenant_id PK,FK
        uuid id PK
        uuid account_id FK
        uuid plan_id FK
        uuid catalog_revision_id FK
        timestamp_with_time_zone window_start
        timestamp_with_time_zone window_end
        bursar_credit_numeric allowance
        bursar_credit_numeric reserved
        bursar_credit_numeric consumed
    }
    billing_auto_recharge_attempts {
        uuid tenant_id FK
        uuid id PK
        uuid subject_id FK
        text provider
        text provider_environment
        text idempotency_key
        bursar_recharge_attempt_status state
        uuid topup_id FK
        uuid catalog_revision_id FK
        integer quantity
        timestamp_with_time_zone window_start
        timestamp_with_time_zone window_end
        bigint quoted_amount_minor
        text currency
        text provider_attempt_id
        text failure_code
        text failure_message
        jsonb metadata
        timestamp_with_time_zone created_at
        timestamp_with_time_zone updated_at
    }
    billing_auto_recharge_profiles {
        uuid tenant_id PK,FK
        uuid subject_id PK,FK
        boolean enabled
        boolean armed
        text state
        text provider
        text provider_environment PK
        uuid catalog_revision_id FK
        uuid topup_id FK
        integer quantity
        bursar_credit_numeric threshold
        bursar_credit_numeric rearm_above
        integer max_consecutive_failures
        integer consecutive_failures
        timestamp_with_time_zone last_attempt_at
        timestamp_with_time_zone updated_at
    }
    billing_checkout_intents {
        uuid tenant_id FK
        uuid id PK
        uuid subject_id FK
        uuid account_id FK
        text provider
        text provider_environment
        text checkout_kind
        text product_key
        text region
        uuid catalog_revision_id FK
        text operation_key
        bytea request_digest
        text status
        text provider_session_id
        text provider_customer_id
        text checkout_url
        timestamp_with_time_zone expires_at
        timestamp_with_time_zone created_at
        timestamp_with_time_zone updated_at
        timestamp_with_time_zone dispatch_started_at
    }
    billing_credit_grants {
        uuid tenant_id PK,FK
        uuid id PK
        uuid payment_id FK
        uuid subject_id FK
        uuid topup_id FK
        uuid subscription_id FK
        uuid offer_id FK
        uuid catalog_revision_id FK
        bursar_credit_numeric configured_credits
        integer quantity
        jsonb expiry_policy_snapshot
        uuid ledger_entry_id FK
        uuid billing_event_id FK
        text cycle_reference
        timestamp_with_time_zone created_at
    }
    billing_customers {
        uuid tenant_id FK
        uuid id PK
        uuid subject_id FK
        text provider
        text provider_environment
        text provider_customer_id
        text email
        jsonb metadata
        timestamp_with_time_zone created_at
    }
    billing_disputes {
        uuid tenant_id FK
        uuid id PK
        uuid subject_id FK
        text provider FK
        text provider_environment FK
        text provider_dispute_id
        uuid payment_id FK
        text status
        text reason
        timestamp_with_time_zone provider_updated_at
        jsonb metadata
        timestamp_with_time_zone created_at
    }
    billing_event_payloads {
        uuid tenant_id FK
        uuid event_id PK,FK
        timestamp_with_time_zone received_at PK,FK
        jsonb envelope
        timestamp_with_time_zone created_at
    }
    billing_events {
        uuid tenant_id FK
        uuid id PK
        uuid subject_id FK
        text provider
        text provider_environment
        text provider_event_id
        text event_type
        text cycle_reference
        text settlement_reference
        uuid resolved_topup_id FK
        text dodo_precise_identity
        smallint dodo_identity_version
        bytea envelope_digest
        timestamp_with_time_zone payload_received_at
        timestamp_with_time_zone payload_archived_at
        text payload_object_key
        text payload_object_version
        bursar_billing_event_status status
        integer attempt_count
        uuid claim_token
        timestamp_with_time_zone claim_expires_at
        text last_error
        timestamp_with_time_zone completed_at
        timestamp_with_time_zone created_at
    }
    billing_invoices {
        uuid tenant_id FK
        uuid id PK
        uuid subject_id FK
        text provider FK
        text provider_environment FK
        text provider_invoice_id
        uuid subscription_id FK
        text status
        bigint amount_due_minor
        bigint amount_paid_minor
        text currency
        timestamp_with_time_zone period_start
        timestamp_with_time_zone period_end
        timestamp_with_time_zone provider_updated_at
        jsonb metadata
        timestamp_with_time_zone created_at
        timestamp_with_time_zone updated_at
    }
    billing_payments {
        uuid tenant_id PK,FK
        uuid id PK
        uuid subject_id FK
        uuid topup_id FK
        text provider
        text provider_environment
        text provider_payment_id
        text provider_invoice_id
        bigint amount_minor
        bigint tax_minor
        text currency
        text purpose
        bursar_billing_payment_status status
        timestamp_with_time_zone provider_updated_at
        timestamp_with_time_zone status_changed_at
        jsonb metadata
        timestamp_with_time_zone created_at
    }
    billing_preferences {
        uuid tenant_id PK,FK
        uuid subject_id PK,FK
        boolean auto_recharge
        boolean overage_protection
        boolean email_notifications
        boolean usage_alerts
        boolean invoice_reminders
    }
    billing_refund_grants {
        uuid tenant_id PK,FK
        uuid refund_id PK,FK
        uuid grant_id FK
        bursar_credit_numeric credit_amount
        uuid ledger_entry_id FK
    }
    billing_refunds {
        uuid tenant_id PK,FK
        uuid id PK
        uuid payment_id FK
        text provider
        text provider_environment
        text provider_refund_id
        bigint amount_minor
        text currency
        text status
        text reason
        jsonb metadata
        timestamp_with_time_zone provider_updated_at
        timestamp_with_time_zone created_at
    }
    billing_subscription_changes {
        uuid tenant_id FK
        bigint id PK
        uuid subscription_id FK
        text state
        uuid from_offer_id FK
        uuid from_catalog_revision_id FK
        uuid to_offer_id FK
        uuid to_catalog_revision_id FK
        timestamp_with_time_zone effective_at
        text effective_behavior
        text proration_behavior
        text provider_operation_id
        text idempotency_key
        text region
        text error_message
        timestamp_with_time_zone created_at
        timestamp_with_time_zone updated_at
        text quote_fingerprint
    }
    billing_subscription_conflicts {
        uuid tenant_id FK
        bigint id PK
        uuid subject_id FK
        text provider
        text provider_environment
        text duplicate_provider_subscription_id
        uuid existing_subscription_id FK
        uuid billing_event_id FK
        jsonb metadata
        timestamp_with_time_zone created_at
    }
    billing_subscriptions {
        uuid tenant_id PK,FK
        uuid id PK
        uuid subject_id FK
        text provider
        text provider_environment
        text provider_subscription_id
        text provider_customer_id
        uuid offer_id FK
        uuid catalog_revision_id FK
        bursar_billing_subscription_status status
        timestamp_with_time_zone current_period_start
        timestamp_with_time_zone current_period_end
        timestamp_with_time_zone trial_end
        timestamp_with_time_zone cancel_at
        boolean cancel_at_period_end
        timestamp_with_time_zone ended_at
        timestamp_with_time_zone grace_ends_at
        timestamp_with_time_zone grace_expired_at
        timestamp_with_time_zone provider_updated_at
        timestamp_with_time_zone entitlement_provider_updated_at
        uuid entitlement_billing_event_id FK
        text entitlement_reconciliation_outcome
        timestamp_with_time_zone status_changed_at
        jsonb metadata
        timestamp_with_time_zone created_at
        timestamp_with_time_zone entitlement_selected_at
        timestamp_with_time_zone entitlement_deselected_at
    }
    cancelled_charge_keys {
        uuid tenant_id PK,FK
        uuid account_id PK,FK
        text idempotency_key PK
        timestamp_with_time_zone created_at
    }
    catalog_activation_history {
        uuid tenant_id FK
        bigint id PK
        uuid catalog_revision_id FK
        timestamp_with_time_zone activated_at
        timestamp_with_time_zone deactivated_at
        text label
    }
    catalog_admission_policies {
        uuid tenant_id PK,FK
        uuid catalog_revision_id PK,FK
        text policy_key PK
        jsonb definition
        integer max_in_flight
    }
    catalog_auto_recharge_policies {
        uuid tenant_id PK,FK
        uuid catalog_revision_id PK,FK
        text eligible_topup_keys
        text default_topup_key FK
        integer quantity_min
        integer quantity_max
        integer quantity
        bursar_credit_numeric balance_min
        bursar_credit_numeric balance_max
        bursar_credit_numeric balance_below
        bursar_credit_numeric rearm_above
        integer max_purchases
        bigint max_charge_minor
        integer cooldown_seconds
        integer max_consecutive_failures
        text failure_action
        text period_unit
        integer period_count
        text period_anchor
        text period_timezone
        jsonb definition
    }
    catalog_buckets {
        uuid tenant_id PK,FK
        uuid catalog_revision_id PK,FK
        text bucket_key PK
        integer priority
        jsonb expiry_policy
        boolean is_default
    }
    catalog_credit_policies {
        uuid tenant_id PK,FK
        uuid catalog_revision_id PK,FK
        text policy_key PK
        text policy_type
        bursar_credit_numeric credit_limit
    }
    catalog_entitlement_features {
        uuid tenant_id PK,FK
        uuid catalog_revision_id PK,FK
        text feature_key PK
        jsonb definition
        text value_type
        jsonb default_value
    }
    catalog_grant_awards {
        uuid tenant_id PK,FK
        uuid id PK
        uuid catalog_revision_id FK
        uuid grant_program_id FK
        integer award_index
        text recipient
        bursar_credit_numeric amount
        text bucket_key FK
        jsonb expiry_policy
    }
    catalog_grant_programs {
        uuid tenant_id PK,FK
        uuid id PK
        uuid catalog_revision_id FK
        text program_key
        text trigger_type
        jsonb availability
        jsonb eligibility
        integer max_awards_per_subject
        text idempotency_scope
    }
    catalog_offers {
        uuid tenant_id PK,FK
        uuid id PK
        uuid catalog_revision_id FK
        text offer_key
        text display_name
        text description
        integer sort_order
        jsonb availability
        bigint amount_minor
        text currency
        text tax_behavior
        text plan_key FK
        text billing_unit
        integer billing_count
        jsonb trial_policy
        bursar_credit_numeric cycle_grant_amount
        text cycle_grant_bucket_key FK
        text cycle_grant_renewal
        jsonb cycle_grant_expiry_policy
        jsonb definition
    }
    catalog_plan_features {
        uuid tenant_id PK,FK
        uuid catalog_revision_id PK,FK
        text plan_key PK,FK
        text feature_key PK,FK
        jsonb feature_value
    }
    catalog_plan_quotas {
        uuid tenant_id PK,FK
        uuid id PK
        uuid catalog_revision_id FK
        text plan_key FK
        text quota_key
        text operation_key
        text measure_key
        bursar_credit_numeric quota_limit
        jsonb window_policy
        text enforcement
        integer emit_at_percent
        jsonb definition
    }
    catalog_plans {
        uuid tenant_id PK,FK
        uuid id PK
        uuid catalog_revision_id FK
        text plan_key
        text display_name
        text description
        text rate_card
        text allowed_operations
        text credit_policy_key FK
        text admission_policy_key FK
        text default_rollout
        bursar_credit_numeric credit_allowance_amount
        integer credit_allowance_priority
        text credit_allowance_bucket FK
        text credit_allowance_reset_unit
        integer credit_allowance_reset_count
        text credit_allowance_reset_anchor
        text credit_allowance_reset_timezone
        jsonb definition
    }
    catalog_provider_refs {
        uuid tenant_id PK,FK
        uuid catalog_revision_id PK,FK
        text provider PK
        text provider_environment PK
        text lookup_type PK
        text lookup_value PK
        text object_type
        text object_key
    }
    catalog_revisions {
        uuid tenant_id PK,FK
        uuid id PK
        bigint revision_no
        integer yaml_schema_version
        jsonb source_document
        bytea digest
        bursar_catalog_revision_status status
        text label
        timestamp_with_time_zone created_at
        timestamp_with_time_zone published_at
        timestamp_with_time_zone activated_at
        timestamp_with_time_zone retired_at
    }
    catalog_topups {
        uuid tenant_id PK,FK
        uuid id PK
        uuid catalog_revision_id FK
        text topup_key
        text display_name
        text description
        integer sort_order
        jsonb availability
        bigint amount_minor
        text currency
        text tax_behavior
        bursar_credit_numeric credits_per_unit
        text bucket_key FK
        integer min_quantity
        integer max_quantity
        integer default_quantity
        jsonb expiry_policy
        text lot_behavior
        jsonb definition
    }
    credit_accounts {
        uuid tenant_id FK
        uuid id PK
        uuid subject_id FK
        text account_kind
        bursar_credit_numeric balance
        bursar_credit_total lifetime_purchased
        jsonb signup_receipt
        bigint version
        timestamp_with_time_zone created_at
    }
    credit_lease_quota_reservations {
        uuid tenant_id PK,FK
        uuid lease_id PK,FK
        uuid catalog_quota_id PK,FK
        uuid quota_window_id FK
        bursar_credit_numeric amount
        timestamp_with_time_zone released_at
        timestamp_with_time_zone created_at
    }
    credit_leases {
        uuid tenant_id PK,FK
        uuid id PK
        uuid account_id FK
        text operation
        text feature
        jsonb measures
        jsonb dimensions
        jsonb metadata
        uuid catalog_revision_id FK
        uuid plan_id FK
        bursar_credit_numeric reserved_amount
        bursar_credit_numeric reserved_allowance
        uuid allowance_window_id FK
        bursar_credit_numeric minimum_balance
        integer max_concurrent
        timestamp_with_time_zone expires_at
        bursar_lease_status status
        text idempotency_key
        bytea request_digest
        bytea settlement_request_digest
        uuid usage_charge_id FK
        timestamp_with_time_zone created_at
        timestamp_with_time_zone updated_at
        boolean deferred_settlement
    }
    credit_ledger_entries {
        uuid tenant_id PK,FK
        uuid id PK
        uuid account_id FK
        bursar_ledger_entry_kind kind
        bursar_credit_numeric amount
        bursar_credit_numeric balance_after
        bursar_credit_total lifetime_purchased_after
        text resolved_bucket_key
        uuid reference_entry_id FK
        uuid catalog_revision_id FK
        text idempotency_key
        bytea request_digest
        text operation
        jsonb metadata
        timestamp_with_time_zone created_at
    }
    credit_lot_allocations {
        uuid tenant_id PK,FK
        bigint id PK
        uuid debit_entry_id FK
        uuid lot_id FK
        bursar_credit_numeric amount
        text allocation_kind
        timestamp_with_time_zone created_at
    }
    credit_lot_restorations {
        uuid tenant_id PK,FK
        uuid id PK
        uuid refund_entry_id FK
        bigint original_allocation_id FK
        uuid lot_id FK
        bursar_credit_numeric amount
        timestamp_with_time_zone created_at
    }
    credit_lot_source_allocations {
        uuid tenant_id PK,FK
        bigint id PK
        bigint lot_allocation_id FK
        uuid lot_source_id FK
        bursar_credit_numeric amount
        timestamp_with_time_zone created_at
    }
    credit_lot_source_restorations {
        uuid tenant_id PK,FK
        uuid lot_restoration_id PK,FK
        bigint source_allocation_id PK,FK
        bursar_credit_numeric amount
        timestamp_with_time_zone created_at
    }
    credit_lot_sources {
        uuid tenant_id PK,FK
        uuid id PK
        uuid lot_id FK
        uuid ledger_entry_id FK
        bursar_credit_numeric amount
        text source_type
        timestamp_with_time_zone created_at
    }
    credit_lots {
        uuid tenant_id PK,FK
        uuid id PK
        uuid account_id FK
        uuid source_entry_id FK
        uuid catalog_revision_id FK
        text bucket_key FK
        integer priority
        bursar_credit_numeric granted
        bursar_credit_numeric consumed
        timestamp_with_time_zone expires_at
        jsonb expiry_policy_snapshot
        text source_type
        timestamp_with_time_zone created_at
    }
    credit_plan_migrations {
        uuid tenant_id FK
        uuid id PK
        uuid from_plan_id FK
        uuid to_plan_id FK
        uuid cursor_account_id
        integer migrated_count
        text status
        timestamp_with_time_zone created_at
    }
    credit_team_members {
        uuid tenant_id PK,FK
        uuid team_id PK,FK
        uuid subject_id PK,FK
        text role
        bursar_credit_numeric spend_cap
        timestamp_with_time_zone created_at
        timestamp_with_time_zone left_at
    }
    credit_team_usage_charges {
        uuid tenant_id PK,FK
        uuid team_id PK,FK
        uuid subject_id FK
        uuid ledger_entry_id FK
        text operation
        bursar_credit_numeric amount
        bursar_credit_numeric balance_after
        jsonb metadata
        text idempotency_key PK
        bytea request_digest
        timestamp_with_time_zone created_at
    }
    credit_teams {
        uuid tenant_id PK,FK
        uuid id PK
        uuid subject_id FK
        text name
        text creation_idempotency_key
        bytea creation_request_digest
        timestamp_with_time_zone created_at
    }
    credit_usage_charges {
        uuid tenant_id FK
        uuid id PK
        uuid account_id FK
        text operation
        timestamp_with_time_zone event_at
        bursar_credit_numeric requested
        bursar_credit_numeric charged
        bursar_credit_numeric allowance_requested
        uuid allowance_window_id FK
        bursar_credit_numeric allowance_covered
        text billing_disposition
        uuid catalog_revision_id FK
        uuid plan_id FK
        text rate_card_key
        uuid ledger_entry_id FK
        bursar_credit_numeric zero_charge_balance
        uuid correction_of_charge_id
        text idempotency_key
        bytea request_digest
        timestamp_with_time_zone created_at
    }
    event_outbox {
        uuid tenant_id FK
        bigint id PK
        text topic
        text aggregate_type
        uuid aggregate_id
        text idempotency_key
        smallint payload_version
        jsonb payload
        text status
        integer attempt_count
        timestamp_with_time_zone available_at
        uuid claim_token
        text last_error
        timestamp_with_time_zone delivered_at
        timestamp_with_time_zone created_at
        timestamp_with_time_zone updated_at
    }
    grant_award_executions {
        uuid tenant_id PK,FK
        uuid grant_event_id PK,FK
        uuid catalog_grant_award_id PK,FK
        uuid grant_program_id PK,FK
        uuid recipient_subject_id FK
        uuid ledger_entry_id FK
        timestamp_with_time_zone granted_at
    }
    grant_program_events {
        uuid tenant_id FK
        uuid id PK
        uuid catalog_revision_id FK
        uuid grant_program_id FK
        text program_key
        uuid subject_id FK
        text event_key
        text idempotency_scope
        uuid referrer_subject_id FK
        jsonb metadata
        timestamp_with_time_zone occurred_at
        timestamp_with_time_zone created_at
    }
    plan_assignment_changes {
        uuid tenant_id FK
        bigint id PK
        uuid account_id FK
        uuid from_plan_id FK
        uuid to_plan_id FK
        text change_kind
        boolean pin_overridden
        timestamp_with_time_zone effective_at
        text state
        text reason
        text error_message
        timestamp_with_time_zone created_at
        timestamp_with_time_zone applied_at
    }
    quota_events {
        uuid tenant_id FK
        uuid id PK
        uuid account_id FK
        uuid quota_window_id FK
        uuid usage_charge_id FK
        text event_type
        integer threshold_percent
        text idempotency_key
        timestamp_with_time_zone created_at
    }
    quota_usage_events {
        uuid tenant_id PK,FK
        uuid id PK
        uuid account_id FK
        uuid plan_id FK
        uuid catalog_revision_id FK
        uuid catalog_quota_id FK
        text quota_key
        text operation_key
        text measure_key
        bursar_credit_numeric amount
        timestamp_with_time_zone event_at
        uuid usage_charge_id FK
        uuid quota_window_id FK
        uuid correction_of_event_id FK
        text idempotency_key
        bytea request_digest
        jsonb metadata
        timestamp_with_time_zone created_at
    }
    quota_windows {
        uuid tenant_id PK,FK
        uuid id PK
        uuid account_id FK
        uuid plan_id FK
        uuid catalog_revision_id FK
        text quota_key
        text operation_key
        text measure_key
        timestamp_with_time_zone window_start
        timestamp_with_time_zone window_end
        bursar_credit_numeric quota_limit
        bursar_credit_numeric reserved
        bursar_credit_numeric consumed
        text enforcement
        timestamp_with_time_zone created_at
    }
    schema_migrations {
        text version PK
        text checksum
        timestamp_with_time_zone applied_at
    }
    storage_settings {
        boolean singleton PK
        integer usage_payload_retention_days
        integer quota_event_retention_days
        integer quota_max_lateness_seconds
        integer quota_correction_window_days
        integer quota_retention_safety_days
        integer billing_payload_retention_days
        integer quota_notification_retention_days
        integer terminal_lease_payload_retention_days
        integer usage_rollup_retention_days
        integer outbox_delivered_retention_days
        integer outbox_max_retention_days
        integer maintenance_interval_seconds
        integer maintenance_batch_size
        integer maintenance_lock_timeout_ms
        timestamp_with_time_zone last_maintenance_at
        timestamp_with_time_zone updated_at
    }
    subjects {
        uuid tenant_id PK,FK
        uuid id PK
        timestamp_with_time_zone pseudonymized_at
        timestamp_with_time_zone created_at
    }
    tenants {
        uuid id PK
        text slug
        text display_name
        text provider_environment
        text usage_backend
        text usage_cutover_target
        timestamp_with_time_zone usage_cutover_cutoff
        text status
        timestamp_with_time_zone created_at
    }
    usage_backend_cutover_items {
        uuid tenant_id PK,FK
        uuid charge_id PK,FK
        timestamp_with_time_zone event_at PK,FK
        text digest
    }
    usage_charge_payloads {
        uuid tenant_id FK
        uuid charge_id PK,FK
        timestamp_with_time_zone event_at PK,FK
        jsonb measures
        text feature
        text model
        text region
        jsonb dimensions
        jsonb metadata
        timestamp_with_time_zone created_at
    }
    usage_charge_reversals {
        uuid tenant_id FK
        uuid id PK
        uuid account_id FK
        uuid charge_id FK
        text idempotency_key
        bytea request_digest
        uuid refund_entry_id FK
        text reason
        jsonb metadata
        bursar_credit_numeric refunded_amount
        bursar_credit_numeric allowance_restored
        timestamp_with_time_zone created_at
    }
    usage_daily_rollups {
        uuid tenant_id FK
        date usage_day PK
        uuid account_id PK,FK
        text model_key PK
        smallint rollup_shard PK
        bursar_credit_total charged
        bigint charge_count
    }
    usage_rollup_contributions {
        uuid tenant_id PK,FK
        uuid charge_id PK,FK
        timestamp_with_time_zone event_at PK,FK
    }
    catalog_plans ||--o{ account_plan_assignment_history : "tenant_id, plan_id, catalog_revision_id, plan_key to tenant_id, id, catalog_revision_id, plan_key"
    credit_accounts ||--o{ account_plan_assignment_history : "tenant_id, account_id to tenant_id, id"
    billing_subscriptions |o--o{ account_plan_assignment_history : "tenant_id, source_id to tenant_id, id"
    credit_accounts ||--o| account_plan_assignments : "tenant_id, account_id to tenant_id, id"
    catalog_plans ||--o{ account_plan_assignments : "tenant_id, plan_id, catalog_revision_id, plan_key to tenant_id, id, catalog_revision_id, plan_key"
    billing_subscriptions |o--o{ account_plan_assignments : "tenant_id, source_id to tenant_id, id"
    credit_accounts ||--o{ allowance_windows : "tenant_id, account_id to tenant_id, id"
    catalog_plans ||--o{ allowance_windows : "tenant_id, plan_id, catalog_revision_id to tenant_id, id, catalog_revision_id"
    catalog_topups ||--o{ billing_auto_recharge_attempts : "tenant_id, topup_id, catalog_revision_id to tenant_id, id, catalog_revision_id"
    subjects ||--o{ billing_auto_recharge_attempts : "tenant_id, subject_id to tenant_id, id"
    catalog_topups |o--o{ billing_auto_recharge_profiles : "tenant_id, topup_id, catalog_revision_id to tenant_id, id, catalog_revision_id"
    subjects ||--o{ billing_auto_recharge_profiles : "tenant_id, subject_id to tenant_id, id"
    subjects ||--o{ billing_checkout_intents : "tenant_id, account_id to tenant_id, id"
    catalog_revisions ||--o{ billing_checkout_intents : "tenant_id, catalog_revision_id to tenant_id, id"
    subjects ||--o{ billing_checkout_intents : "tenant_id, subject_id to tenant_id, id"
    billing_events |o--o| billing_credit_grants : "tenant_id, billing_event_id to tenant_id, id"
    credit_ledger_entries ||--o| billing_credit_grants : "tenant_id, ledger_entry_id to tenant_id, id"
    catalog_offers |o--o{ billing_credit_grants : "tenant_id, offer_id, catalog_revision_id to tenant_id, id, catalog_revision_id"
    billing_payments |o--o| billing_credit_grants : "tenant_id, payment_id, subject_id to tenant_id, id, subject_id"
    subjects ||--o{ billing_credit_grants : "tenant_id, subject_id to tenant_id, id"
    billing_subscriptions |o--o{ billing_credit_grants : "tenant_id, subject_id, subscription_id to tenant_id, subject_id, id"
    catalog_topups |o--o{ billing_credit_grants : "tenant_id, topup_id, catalog_revision_id to tenant_id, id, catalog_revision_id"
    subjects ||--o{ billing_customers : "tenant_id, subject_id to tenant_id, id"
    billing_payments ||--o{ billing_disputes : "tenant_id, subject_id, payment_id, provider, provider_environment to tenant_id, subject_id, id, provider, provider_environment"
    billing_events ||--o| billing_event_payloads : "received_at, event_id, tenant_id to payload_received_at, id, tenant_id"
    tenants ||--o{ billing_events : "tenant_id to id"
    catalog_topups |o--o{ billing_events : "tenant_id, resolved_topup_id to tenant_id, id"
    subjects |o--o{ billing_events : "tenant_id, subject_id to tenant_id, id"
    subjects ||--o{ billing_invoices : "tenant_id, subject_id to tenant_id, id"
    billing_subscriptions |o--o{ billing_invoices : "tenant_id, subscription_id, subject_id, provider, provider_environment to tenant_id, id, subject_id, provider, provider_environment"
    subjects ||--o{ billing_payments : "tenant_id, subject_id to tenant_id, id"
    catalog_topups |o--o{ billing_payments : "tenant_id, topup_id to tenant_id, id"
    subjects ||--o| billing_preferences : "tenant_id, subject_id to tenant_id, id"
    billing_credit_grants ||--o{ billing_refund_grants : "tenant_id, grant_id to tenant_id, id"
    credit_ledger_entries |o--o| billing_refund_grants : "tenant_id, ledger_entry_id to tenant_id, id"
    billing_refunds ||--o| billing_refund_grants : "tenant_id, refund_id to tenant_id, id"
    billing_payments ||--o{ billing_refunds : "tenant_id, payment_id to tenant_id, id"
    catalog_offers ||--o{ billing_subscription_changes : "tenant_id, from_offer_id, from_catalog_revision_id to tenant_id, id, catalog_revision_id"
    billing_subscriptions ||--o{ billing_subscription_changes : "tenant_id, subscription_id to tenant_id, id"
    catalog_offers ||--o{ billing_subscription_changes : "tenant_id, to_offer_id, to_catalog_revision_id to tenant_id, id, catalog_revision_id"
    billing_subscriptions |o--o{ billing_subscription_conflicts : "tenant_id, existing_subscription_id to tenant_id, id"
    billing_events |o--o{ billing_subscription_conflicts : "tenant_id, billing_event_id to tenant_id, id"
    tenants ||--o{ billing_subscription_conflicts : "tenant_id to id"
    subjects |o--o{ billing_subscription_conflicts : "tenant_id, subject_id to tenant_id, id"
    billing_events |o--o{ billing_subscriptions : "tenant_id, entitlement_billing_event_id to tenant_id, id"
    catalog_offers ||--o{ billing_subscriptions : "tenant_id, offer_id, catalog_revision_id to tenant_id, id, catalog_revision_id"
    subjects ||--o{ billing_subscriptions : "tenant_id, subject_id to tenant_id, id"
    credit_accounts ||--o{ cancelled_charge_keys : "tenant_id, account_id to tenant_id, id"
    catalog_revisions ||--o{ catalog_activation_history : "tenant_id, catalog_revision_id to tenant_id, id"
    catalog_revisions ||--o{ catalog_admission_policies : "tenant_id, catalog_revision_id to tenant_id, id"
    catalog_revisions ||--o| catalog_auto_recharge_policies : "tenant_id, catalog_revision_id to tenant_id, id"
    catalog_topups ||--o| catalog_auto_recharge_policies : "tenant_id, catalog_revision_id, default_topup_key to tenant_id, catalog_revision_id, topup_key"
    catalog_revisions ||--o{ catalog_buckets : "tenant_id, catalog_revision_id to tenant_id, id"
    catalog_revisions ||--o{ catalog_credit_policies : "tenant_id, catalog_revision_id to tenant_id, id"
    catalog_revisions ||--o{ catalog_entitlement_features : "tenant_id, catalog_revision_id to tenant_id, id"
    catalog_buckets ||--o{ catalog_grant_awards : "tenant_id, catalog_revision_id, bucket_key to tenant_id, catalog_revision_id, bucket_key"
    catalog_grant_programs ||--o{ catalog_grant_awards : "tenant_id, grant_program_id, catalog_revision_id to tenant_id, id, catalog_revision_id"
    catalog_revisions ||--o{ catalog_grant_programs : "tenant_id, catalog_revision_id to tenant_id, id"
    catalog_buckets |o--o{ catalog_offers : "tenant_id, catalog_revision_id, cycle_grant_bucket_key to tenant_id, catalog_revision_id, bucket_key"
    catalog_revisions ||--o{ catalog_offers : "tenant_id, catalog_revision_id to tenant_id, id"
    catalog_plans ||--o{ catalog_offers : "tenant_id, catalog_revision_id, plan_key to tenant_id, catalog_revision_id, plan_key"
    catalog_entitlement_features ||--o{ catalog_plan_features : "tenant_id, catalog_revision_id, feature_key to tenant_id, catalog_revision_id, feature_key"
    catalog_plans ||--o{ catalog_plan_features : "tenant_id, catalog_revision_id, plan_key to tenant_id, catalog_revision_id, plan_key"
    catalog_plans ||--o{ catalog_plan_quotas : "tenant_id, catalog_revision_id, plan_key to tenant_id, catalog_revision_id, plan_key"
    catalog_admission_policies |o--o{ catalog_plans : "tenant_id, catalog_revision_id, admission_policy_key to tenant_id, catalog_revision_id, policy_key"
    catalog_buckets |o--o{ catalog_plans : "tenant_id, catalog_revision_id, credit_allowance_bucket to tenant_id, catalog_revision_id, bucket_key"
    catalog_credit_policies |o--o{ catalog_plans : "tenant_id, catalog_revision_id, credit_policy_key to tenant_id, catalog_revision_id, policy_key"
    catalog_revisions ||--o{ catalog_plans : "tenant_id, catalog_revision_id to tenant_id, id"
    catalog_revisions ||--o{ catalog_provider_refs : "tenant_id, catalog_revision_id to tenant_id, id"
    tenants ||--o{ catalog_revisions : "tenant_id to id"
    catalog_buckets ||--o{ catalog_topups : "tenant_id, catalog_revision_id, bucket_key to tenant_id, catalog_revision_id, bucket_key"
    catalog_revisions ||--o{ catalog_topups : "tenant_id, catalog_revision_id to tenant_id, id"
    subjects ||--o{ credit_accounts : "tenant_id, subject_id to tenant_id, id"
    catalog_plan_quotas ||--o{ credit_lease_quota_reservations : "tenant_id, catalog_quota_id to tenant_id, id"
    credit_leases ||--o{ credit_lease_quota_reservations : "tenant_id, lease_id to tenant_id, id"
    quota_windows |o--o{ credit_lease_quota_reservations : "tenant_id, quota_window_id to tenant_id, id"
    credit_accounts ||--o{ credit_leases : "tenant_id, account_id to tenant_id, id"
    allowance_windows |o--o{ credit_leases : "tenant_id, allowance_window_id, account_id to tenant_id, id, account_id"
    catalog_revisions ||--o{ credit_leases : "tenant_id, catalog_revision_id to tenant_id, id"
    catalog_plans |o--o{ credit_leases : "tenant_id, catalog_revision_id, plan_id to tenant_id, catalog_revision_id, id"
    credit_usage_charges |o--o| credit_leases : "tenant_id, usage_charge_id, account_id to tenant_id, id, account_id"
    credit_accounts ||--o{ credit_ledger_entries : "tenant_id, account_id to tenant_id, id"
    catalog_revisions |o--o{ credit_ledger_entries : "tenant_id, catalog_revision_id to tenant_id, id"
    credit_ledger_entries |o--o{ credit_ledger_entries : "tenant_id, reference_entry_id to tenant_id, id"
    credit_ledger_entries ||--o{ credit_lot_allocations : "tenant_id, debit_entry_id to tenant_id, id"
    credit_lots ||--o{ credit_lot_allocations : "tenant_id, lot_id to tenant_id, id"
    credit_lots ||--o{ credit_lot_restorations : "tenant_id, lot_id to tenant_id, id"
    credit_lot_allocations ||--o{ credit_lot_restorations : "tenant_id, original_allocation_id to tenant_id, id"
    credit_ledger_entries ||--o{ credit_lot_restorations : "tenant_id, refund_entry_id to tenant_id, id"
    credit_lot_allocations ||--o{ credit_lot_source_allocations : "tenant_id, lot_allocation_id to tenant_id, id"
    credit_lot_sources ||--o{ credit_lot_source_allocations : "tenant_id, lot_source_id to tenant_id, id"
    credit_lot_restorations ||--o{ credit_lot_source_restorations : "tenant_id, lot_restoration_id to tenant_id, id"
    credit_lot_source_allocations ||--o{ credit_lot_source_restorations : "tenant_id, source_allocation_id to tenant_id, id"
    credit_ledger_entries ||--o| credit_lot_sources : "tenant_id, ledger_entry_id to tenant_id, id"
    credit_lots ||--o{ credit_lot_sources : "tenant_id, lot_id to tenant_id, id"
    credit_accounts ||--o{ credit_lots : "tenant_id, account_id to tenant_id, id"
    catalog_buckets ||--o{ credit_lots : "tenant_id, catalog_revision_id, bucket_key to tenant_id, catalog_revision_id, bucket_key"
    credit_ledger_entries ||--o| credit_lots : "tenant_id, source_entry_id to tenant_id, id"
    catalog_plans |o--o{ credit_plan_migrations : "tenant_id, from_plan_id to tenant_id, id"
    catalog_plans ||--o{ credit_plan_migrations : "tenant_id, to_plan_id to tenant_id, id"
    subjects ||--o{ credit_team_members : "tenant_id, subject_id to tenant_id, id"
    credit_teams ||--o{ credit_team_members : "tenant_id, team_id to tenant_id, id"
    credit_ledger_entries |o--o| credit_team_usage_charges : "tenant_id, ledger_entry_id to tenant_id, id"
    credit_team_members ||--o{ credit_team_usage_charges : "tenant_id, team_id, subject_id to tenant_id, team_id, subject_id"
    subjects ||--o| credit_teams : "tenant_id, subject_id to tenant_id, id"
    credit_accounts ||--o{ credit_usage_charges : "tenant_id, account_id to tenant_id, id"
    allowance_windows |o--o{ credit_usage_charges : "tenant_id, allowance_window_id, account_id to tenant_id, id, account_id"
    catalog_revisions |o--o{ credit_usage_charges : "tenant_id, catalog_revision_id to tenant_id, id"
    catalog_plans |o--o{ credit_usage_charges : "tenant_id, catalog_revision_id, plan_id to tenant_id, catalog_revision_id, id"
    credit_ledger_entries |o--o| credit_usage_charges : "tenant_id, ledger_entry_id, account_id to tenant_id, id, account_id"
    tenants ||--o{ event_outbox : "tenant_id to id"
    catalog_grant_awards ||--o{ grant_award_executions : "tenant_id, catalog_grant_award_id, grant_program_id to tenant_id, id, grant_program_id"
    grant_program_events ||--o{ grant_award_executions : "tenant_id, grant_event_id, grant_program_id to tenant_id, id, grant_program_id"
    credit_ledger_entries ||--o| grant_award_executions : "tenant_id, ledger_entry_id to tenant_id, id"
    subjects ||--o{ grant_award_executions : "tenant_id, recipient_subject_id to tenant_id, id"
    catalog_grant_programs ||--o{ grant_program_events : "tenant_id, grant_program_id, catalog_revision_id to tenant_id, id, catalog_revision_id"
    subjects |o--o{ grant_program_events : "tenant_id, referrer_subject_id to tenant_id, id"
    subjects ||--o{ grant_program_events : "tenant_id, subject_id to tenant_id, id"
    credit_accounts ||--o{ plan_assignment_changes : "tenant_id, account_id to tenant_id, id"
    catalog_plans ||--o{ plan_assignment_changes : "tenant_id, from_plan_id to tenant_id, id"
    catalog_plans ||--o{ plan_assignment_changes : "tenant_id, to_plan_id to tenant_id, id"
    quota_windows ||--o{ quota_events : "tenant_id, account_id, quota_window_id to tenant_id, account_id, id"
    credit_usage_charges |o--o{ quota_events : "tenant_id, usage_charge_id, account_id to tenant_id, id, account_id"
    credit_accounts ||--o{ quota_usage_events : "tenant_id, account_id to tenant_id, id"
    quota_windows |o--o{ quota_usage_events : "tenant_id, account_id, quota_window_id to tenant_id, account_id, id"
    catalog_plan_quotas ||--o{ quota_usage_events : "tenant_id, catalog_quota_id to tenant_id, id"
    quota_usage_events |o--o{ quota_usage_events : "tenant_id, correction_of_event_id to tenant_id, id"
    catalog_plans ||--o{ quota_usage_events : "tenant_id, plan_id, catalog_revision_id to tenant_id, id, catalog_revision_id"
    credit_usage_charges |o--o{ quota_usage_events : "tenant_id, usage_charge_id, account_id to tenant_id, id, account_id"
    credit_accounts ||--o{ quota_windows : "tenant_id, account_id to tenant_id, id"
    catalog_plans ||--o{ quota_windows : "tenant_id, plan_id, catalog_revision_id to tenant_id, id, catalog_revision_id"
    tenants ||--o{ subjects : "tenant_id to id"
    credit_usage_charges ||--o| usage_backend_cutover_items : "tenant_id, charge_id, event_at to tenant_id, id, event_at"
    credit_usage_charges ||--o| usage_charge_payloads : "event_at, charge_id, tenant_id to event_at, id, tenant_id"
    credit_usage_charges ||--o| usage_charge_reversals : "tenant_id, charge_id, account_id to tenant_id, id, account_id"
    credit_ledger_entries |o--o{ usage_charge_reversals : "tenant_id, refund_entry_id, account_id to tenant_id, id, account_id"
    credit_accounts ||--o{ usage_daily_rollups : "tenant_id, account_id to tenant_id, id"
    credit_usage_charges ||--o| usage_rollup_contributions : "event_at, tenant_id, charge_id to event_at, tenant_id, id"
```

</SchemaErd>

</details>
